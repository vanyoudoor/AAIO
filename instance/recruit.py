#!/usr/bin/env python3
"""recruit.py <path> [--role <manager|worker|chatbot>] [--group <group>] [--parent <name>]
              [--name <name>] [--description <text>] [--adapter <adapter>]
              [--config <1 or configN>] [--home <dir>]
    recruit.py --remove <path> [--force] [--home <dir>]
    recruit.py --upgrade <path> [--check] [--home <dir>]
    recruit.py --upgrade --all [--check] [--home <dir>]
    recruit.py --switch <path> [--adapter <adapter>] [--config <block>] [--check] [--home <dir>]

Create an instance: make `.aaio/` under <path>, copy in the built parts of the runtime (③, into `runtime/`) and of
this adapter (④, into `adapter/`), create the runtime directories, write a few pointers (under `local/`: home / manager /
workdir / adapter / config), and add the entry to the right table.

    ./recruit.py ~/work/billing                        # top-level manager (default): entry goes into the global table
    ./recruit.py ~/work/billing/w1 --role worker --group billing
    ./recruit.py ~/work/team --parent billing          # add a manager under billing
    ./recruit.py ~/work/site --adapter claude          # this one uses Claude Code as its adapter
    ./recruit.py ~/work/site2 --config 2               # use the global [config2] (default: the first block)

Which table and who is above depend only on the role (managers and workers differ only in identity template and "which table"):

    manager (no --parent)   → global table (tree root); `local/manager` = global directory; creates an empty table of its own
    manager (with --parent) → the parent manager's table; `local/manager` = that manager's directory; creates its own table
    worker                  → its group's table; `local/manager` = that manager's directory

Which adapter (`--adapter`) — decides **which adapter's built parts are copied** into the instance. **Default: same as
the instance above** (a worker follows its `--group` manager, a sub-manager follows `--parent`); only a top-level
manager with nobody to follow uses the default `pi`. Which adapters exist: `./instance/recruit.py --help` lists all the
repository knows. The lists are not in this code: each adapter lists its files in `adapters/<name>/MANIFEST.toml` (format in the comments there). Only "directories in the repository with a MANIFEST.toml" count, so **adding an adapter =
adding a directory**, nothing to change here. External commands each adapter needs are listed there too (`requires`);
missing ones only get a warning when creating an instance, nothing is installed.

Which config block (`--config`; default: same as the instance above; only a top level with nobody to follow picks by the blocks' marks):

    `--config 2` and `--config config2` both work; either writes the block name (one line) into the instance's `local/config` pointer.
    The block's content lives in the **global** `<global dir>/config.toml` (`[config2]` etc.); to change model, key or
    permission mode, edit that global block. Instances have **no** config.toml.

    A block may carry `adapter = "claude"`, saying which adapter it is for. recruit **checks two things on the spot**:
    ① the block does not exist → error and exit (listing the blocks there are); ② the block is marked for another adapter → error and exit.
    **Without `--config`** it picks by this mark: first a block marked for this adapter (or an unmarked one anyone may use),
    which is written into the instance; only if none fits (all marked for others) or there are no blocks at all, it warns and creates the instance anyway.

The name defaults to the last part of the path. **A missing group / parent means nothing is created**. If the
global directory is incomplete it only checks and reports what is missing, building nothing — run `./init.py` first.

`--upgrade` refreshes an **already deployed** instance to the repository's current version — the scripts in an
instance are copies from the moment it was recruited and do not follow repository changes. **Everything is replaced
together** (replacing only ③ or ④ breaks things, e.g. one turn taking two concurrency locks): `runtime/`, `adapter/` (per
that adapter's current list; old files no longer listed are deleted), `roster.py`, `ops.py`. Replaced old files are kept in
`local/upgrade-backup/<time>/`. **The identity file is not changed for it**: an `IDENTITY.md.new` is generated from the
current template (with its original name, role, group and masked key), and a `budget: 0` notice goes into its `inbox/` asking
the model to sync `IDENTITY.md` itself — only it knows its section 3 and what it wrote elsewhere. Nothing else is touched:
key, documents, `inbox/` `outbox/` `sent/`, log and conversations, pointers, `registry.toml`. **A running instance is left
alone and reported.** `--all` walks the whole tree from the root and upgrades each; `--check` only says what would change, touching no file.

`--switch` changes the adapter / config block of a deployed instance; give at least one. Registration and identity stay;
running instances are left alone too. After switching, a new conversation starts the next time there is work; old history
is kept; `--check` shows the plan first.

`--remove` is the reverse (it **is not removed** while running or with unprocessed items in `inbox/` `outbox/`, unless
`--force`): the instance is deleted from **the table it is registered in** — the `registry.toml` of the node that
`local/manager` points to (a top-level manager's pointer is the global directory, so the global table); the name is the
entry whose `path` matches. **Only the registration is removed, no file is touched**: the instance directory, `inbox/`, the
log, its own table (if it has workers) all stay — what goes away is "being on this roster".
"""
import sys
if sys.version_info < (3, 11):   # run straight from the repository with a too-old system python3: say so plainly
    sys.exit("Python 3.11+ is required (tomllib): use the entry installed by init (e.g. `recruit.py`), or `python3.11+ <this script>`.")
from contextlib import nullcontext
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

# ── Knobs ────────────────────────────────────────────────────────────

# Built parts copied into the instance: ③ the runtime into `<instance>/runtime/`, ④ the adapter into `<instance>/adapter/`
RUNTIME_DIR_FROM = (
    (REPO / "instance" / "runtime", Path("runtime"), ("run.py", "deliver.py", "inbox_read_evidence.py", "budget_ledger.py")),
)
ADAPTER_DEFAULT = "pi"                      # without `--adapter`, use pi (the minimal API-based adapter)
ADAPTER_DIR = REPO / "adapters"              # one subdirectory per adapter
MANIFEST_NAME = "MANIFEST.toml"             # the adapter's manifest: which files it brings, what the machine needs
# The identity file is **picked per role**: `instance/runtime/IDENTITY.manager.md` / `IDENTITY.worker.md`;
# in the instance it is always called `IDENTITY.md` (wake messages and the observer look for that name).
IDENTITY_FROM = "IDENTITY.{role}.md"
# Scripts deployed with the instance for the model to use directly: running `./.aaio/roster.py` shows its peers
# without following pointers through registries and other instances' directories.
RUNTIME_FROM = ((REPO / "instance" / "runtime", Path("."), ("roster.py", "ops.py", "jobs_client.py")),)
CONFIG_NAME = "config.toml"                 # the global config (where blocks live); instances no longer have one
BLOCK_PREFIX = "config"                     # global config blocks are all named like `[config1]`, `[config2]`
INSTANCE_DIR = ".aaio"                  # an instance's things live in this folder under the deploy directory


def proc_cmdline(pid) -> str:
    """Command line of process `pid` (to tell "is this pid still ours"). Raises OSError if unreadable / gone.

    On Linux read `/proc/<pid>/cmdline` (arguments separated by NUL); on systems without `/proc` (macOS) ask
    `ps -ww -o command=` (separated by spaces). Callers only do substring checks, so both separators work.
    """
    pid = int(pid)
    if sys.platform.startswith("linux"):
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace")
    try:
        out = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                             capture_output=True, timeout=5)
    except subprocess.SubprocessError as e:
        raise OSError(str(e)) from e
    text = out.stdout.decode("utf-8", "replace").strip()
    if out.returncode != 0 or not text:
        raise ProcessLookupError(pid)
    return text


def read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def read_pointer_text(path: Path) -> str:
    """The one-line value of a pointer file; empty string if unreadable."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def own_config(owner) -> dict:
    """Which adapter and block the instance above uses: read the two pointers in its directory (`local/adapter` / `local/config`).

    Workers follow it by default: a group usually shares an adapter and a config block; no need to repeat them for every recruit.
    """
    if owner is None:
        return {}
    owner = Path(owner)
    return {"adapter": read_pointer_text(owner / ADAPTER_POINTER),
            "config": read_pointer_text(owner / CONFIG_POINTER)}


def adapter_names() -> list:
    """Which adapters the repository has: the subdirectories with a MANIFEST.toml."""
    if not ADAPTER_DIR.is_dir():
        return []
    return sorted(p.parent.name for p in ADAPTER_DIR.glob(f"*/{MANIFEST_NAME}"))


def adapter_manifest(adapter: str) -> dict:
    """This adapter's manifest. Exits on the spot for an unknown adapter (no MANIFEST.toml), listing the ones there are."""
    path = ADAPTER_DIR / adapter / MANIFEST_NAME
    if not path.is_file():
        sys.exit(f"unknown adapter: {adapter}"
                 f" (known: {', '.join(adapter_names()) or 'none'})")
    return read_toml(path)


def copy_plan(adapter: str) -> list:
    """Files this adapter copies into the instance: `[(source dir, target relative dir, file name), …]`.

    ③ the runtime goes into `runtime/` as always; ④'s part is decided by the adapter's own `[[copy]]`.
    """
    root = ADAPTER_DIR / adapter
    plan = list(RUNTIME_DIR_FROM)
    for item in adapter_manifest(adapter).get("copy") or []:
        if not isinstance(item, dict):
            sys.exit(f"{adapter}'s {MANIFEST_NAME} is broken: every [[copy]] must be a table")
        plan.append((root / str(item.get("from") or ""),
                     Path(str(item.get("to") or "adapter")),
                     tuple(str(n) for n in item.get("files") or ())))
    return plan


def warn_requires(adapter: str) -> None:
    """External commands missing on this machine: a warning before creating the instance.

    Same rule as `init.py --check`: only warn, never install — what to install depends on the adapter.
    """
    for cmd in adapter_manifest(adapter).get("requires") or []:
        if not shutil.which(str(cmd)):
            print(f"  ! `{cmd}` not found on this machine: the {adapter} adapter needs it; install it before running")


def block_name(value) -> str:
    """`--config 1` → `config1`; `--config config2` → `config2`; none → `""` (use the first block)."""
    text = str(value or "").strip()
    if not text:
        return ""
    return f"{BLOCK_PREFIX}{text}" if text.isdigit() else text


def config_blocks(home: Path) -> dict:
    """Config blocks in the global config.toml: `{block name: adapter it is marked for}` (in file order).

    - Block names follow the same rule as the adapters (`config_block()` in `adapter/*/run.py`: `k.startswith("config")`,
      value is a table), so any block reported here is one the instance can really select at runtime.
    - "Marked for" is the `adapter = "claude"` line in the block. **Unmarked blocks may be used by anyone** (old or
      hand-written blocks need no change); their value is an empty string. Adapters do not know this key and ignore it.
    - Unreadable (file missing / broken) counts as no blocks at all.
    """
    try:
        data = tomllib.loads((home / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return {key: str(value.get("adapter") or "").strip()
            for key, value in data.items()
            if key.startswith(BLOCK_PREFIX) and isinstance(value, dict)}


def pick_block(blocks: dict, adapter: str) -> str:
    """Which block to pick without `--config`: first one **marked for this adapter** (or unmarked); empty string if all are marked for others."""
    for name, mark in blocks.items():
        if not mark or mark == adapter:
            return name
    return ""
HOME_ENV = "AAIO_HOME"      # overrides the global directory: takes precedence over the pointer below
HOME_POINTER = Path(__file__).resolve().parent.parent / ".aaio-home-path"
                                # repository root: one line = the global directory chosen by init (only written when chosen automatically)


def default_home() -> Path:
    """Default global directory: `AAIO_HOME` → the pointer file at the repository root → `~/.aaio-home`."""
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env).expanduser()
    try:
        text = HOME_POINTER.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return Path(text).expanduser() if text else Path.home() / ".aaio-home"


DEFAULT_HOME = default_home()
REGISTRY_NAME = "registry.toml"             # one table = the instances under one manager
POINTER = Path("local") / "home"            # points to the global directory
MANAGER_POINTER = Path("local") / "manager"   # points to "the node one level above me"
WORKDIR_POINTER = Path("local") / "workdir"   # points to the deploy directory: where the model works
ADAPTER_POINTER = Path("local") / "adapter"   # which adapter I am: one line with its name
CONFIG_POINTER = Path("local") / "config"     # which global config block: one line with its name (not written if empty = first block)
KEY_NAME = Path("local") / "key"            # startup key: only the launcher puts it into the system prompt
IDENTITY_NAME = "IDENTITY.md"               # identity file (the masked key is written here)
KEY_HIDDEN = 4                              # how many digits are blanked in the identity file
HANDOFF_NAME = "HANDOFF.md"                 # the model's own progress notes; recruit creates an empty one
RUNTIME_DIRS = ("inbox", "inbox/read", "outbox", "sent", "running", "blobs", "local")
# New group tables are **off** by default: the manager runs `ops.py scan on` itself to start its group.
TABLE_HEADER = "scan = false\n\n# Registry: the instances under this manager.\n"
ROLES = ("manager", "worker", "chatbot")
ROLE_POINTER = Path("local") / "role"         # role marker: only chatbots write it now; absent = judged by "has its own table"
MAX_DEPTH = 12                              # how many levels down the tree to search at most (guards against loops)
VALUE_OPTIONS = ("--name", "--description", "--role", "--group", "--parent",
                 "--home", "--adapter", "--config")


def installed_python(home: Path) -> str:
    """Which interpreter the scripts installed into an instance should use: the global directory's `bin/python` link
    (created by init); an old global directory without that link falls back to the shebang of the global
    `watch.py`; empty if neither (keeps the source's `#!/usr/bin/env python3`)."""
    link = home / "bin" / "python"
    if os.path.exists(link):
        return str(link)
    try:
        first = (home / "watch.py").read_text(encoding="utf-8").split("\n", 1)[0]
    except OSError:
        return ""
    return first[2:].strip() if first.startswith("#!") else ""


def rewrite_shebang(path: Path, python: str) -> None:
    """Replace the shebang of copied scripts with the interpreter init chose (so they still run by hand when the system python3 is too old)."""
    if not python:
        return
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except OSError:
        return
    if lines and lines[0].startswith("#!"):
        lines[0] = f"#!{python}"
        path.write_text("\n".join(lines), encoding="utf-8")
        path.chmod(path.stat().st_mode | 0o100)  # ZIP extractors can drop owner execute permission


def copy_template(target: Path, adapter: str, role: str, python: str = "") -> int:
    """Copy the built parts per the list (lists live in each adapter's MANIFEST.toml, so omissions are visible).

    Besides this adapter's list, also copy the scripts deployed with every instance (`RUNTIME_FROM`), and the identity
    file **picked per role**. Instances have **no** config.toml: which global block to use comes from the
    `local/config` pointer.
    """
    plan = copy_plan(adapter) + list(RUNTIME_FROM)   # unknown adapter / unreadable manifest: already exited here
    copied = 0
    for source_dir, rel_dir, names in plan:
        for name in names:
            source = source_dir / name
            if not source.is_file():
                sys.exit(f"cannot install: {source} is missing")
            dest = target / rel_dir / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
            rewrite_shebang(dest, python)
            copied += 1
    identity = REPO / "instance" / "runtime" / IDENTITY_FROM.format(role=role)   # identity: picked per role
    if not identity.is_file():
        sys.exit(f"cannot install: {identity} is missing")
    (target / IDENTITY_NAME).write_text(identity.read_text(encoding="utf-8"), encoding="utf-8")
    copied += 1
    return copied


def write_pointer(path: Path, where: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(str(where) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def make_key() -> str:
    """A random startup key (3 groups of 4 hex digits)."""
    raw = uuid.uuid4().hex
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))


def mask_key(key: str) -> str:
    return key[:-KEY_HIDDEN] + "_" * KEY_HIDDEN


def write_identity(inst: Path, key: str, name: str, role: str, group: str) -> None:
    """Fill in the identity file's three sections: **the identity section** (name / role / group + masked key).

    The general working knowledge and "also read" sections stay as they are (identity is the single source of how to work).
    Only the **masked** key is written here; the full one is only given in **the first wake message of a new conversation**.
    """
    path = inst / IDENTITY_NAME
    if not path.is_file():
        return
    text = (path.read_text(encoding="utf-8")
            .replace("{name}", name).replace("{role}", role)
            .replace("{group}", group).replace("{key}", mask_key(key)))
    path.write_text(text, encoding="utf-8")


def read_entries(table: Path) -> list:
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return [e for e in (data.get("instance") or []) if isinstance(e, dict) and e.get("path")]


RESERVED_NAMES = frozenset((".", "..", "user", "human", "system"))


def validate_name(name: str) -> str | None:
    """Instance names are unique in the whole tree and used directly in `to:` / `from:`; they must not clash with addressing / reserved syntax."""
    if not name or any(c.isspace() for c in name):
        return "instance names must not be empty or contain whitespace"
    if "/" in name:
        return f"instance names must not contain `/`: {name}"
    if name.startswith("@") or name in RESERVED_NAMES:
        return f"instance names must not be reserved or start with `@`: {name}"
    return None


def find_instances(home: Path, name: str) -> list:
    """Find every instance directory with this name from the tree root down (only into branches that hold a table)."""
    hits, queue, seen = [], [(home / REGISTRY_NAME, 0)], set()
    while queue:
        table, depth = queue.pop(0)
        try:
            key = table.resolve()
        except OSError:
            key = table
        if depth > MAX_DEPTH or key in seen or not table.is_file():
            continue
        seen.add(key)
        for entry in read_entries(table):
            path = Path(entry["path"])
            if entry.get("name") == name:
                hits.append(path)
            sub = path / REGISTRY_NAME
            if sub.is_file():
                queue.append((sub, depth + 1))
    return hits


def find_instance(home: Path, name: str):
    """Find the single instance directory with this name from the tree root down; duplicates are an explicit error."""
    hits = find_instances(home, name)
    if len(hits) > 1:
        sys.exit(f"the registry tree has several instances named {name} ({', '.join(str(p) for p in hits)}); remove the duplicates first")
    return hits[0] if hits else None


def register(home: Path, table: Path, name: str, target: Path, description: str, role: str) -> str:
    """Add an entry to a table: call registry.py next to this script (the registry has a single writer).
    The entry carries the role — `role = "manager"` without a table in its directory is reported by watch's status."""
    result = subprocess.run(
        [sys.executable, str(HERE / "registry.py"), str(table),
         "add", name, str(target), description, "--role", role],
        capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"writing the registry failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def read_pointer(path: Path):
    try:
        return Path(path.read_text(encoding="utf-8").strip())
    except OSError:
        return None


def pending_files(directory: Path) -> list:
    """Unprocessed message files in this directory (subdirectories, hidden files and half-written `.tmp` do not count)."""
    try:
        return sorted(p.name for p in directory.iterdir()
                      if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp"))
    except OSError:
        return []


def remove_blockers(inst: Path, home: Path) -> list:
    """What must be dealt with before removing it: still running, unread items in inbox, unsent items in outbox.

    Once unregistered, watch no longer calls it and nobody can find it — a running turn finishes with nobody to wrap up,
    messages in its inbox are never handled, and outbox items are never sent (it is off the table, so replies cannot come back).
    """
    out = []
    if is_running(inst, home):
        out.append("it is running a turn (wait for it to finish, or interrupt with `ops.py stop`)")
    inbox, outbox = pending_files(inst / "inbox"), pending_files(inst / "outbox")
    if inbox:
        out.append(f"{len(inbox)} unprocessed in inbox: {', '.join(inbox[:5])}{' …' if len(inbox) > 5 else ''}")
    if outbox:
        out.append(f"{len(outbox)} unsent in outbox: {', '.join(outbox[:5])}{' …' if len(outbox) > 5 else ''}")
    return out


def remove_instance(target: Path, home: Path, force: bool = False) -> int:
    """Remove the instance from the table it is registered in — **only the registration, no files touched**.

    While running, or with unprocessed items in inbox / outbox, it is **not removed** unless `--force`.
    """
    inst = target / INSTANCE_DIR
    node = read_pointer(inst / MANAGER_POINTER)
    if node is None:
        sys.exit(f"{inst} has no {MANAGER_POINTER} pointer — cannot tell which table it is registered in.\n"
                 f"(Not created by recruit? Then remove it by hand: registry.py <table> remove <name>)")
    table = node / REGISTRY_NAME
    name = next((e.get("name") or "" for e in read_entries(table)
                 if Path(e["path"]) == inst), "")
    if not name:
        sys.exit(f"{table} has no entry for {inst} (perhaps already removed, or registered in another table)")
    blockers = remove_blockers(inst, home)
    if blockers and not force:
        sys.exit(f"did not remove \"{name}\" — unfinished business:\n" + "\n".join(f"  · {b}" for b in blockers)
                 + "\nDeal with it first; to remove it now anyway add `--force` (only the registration goes, all of that stays on disk).")
    result = subprocess.run([sys.executable, str(HERE / "registry.py"), str(table), "remove", name],
                            capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"removing the registration failed: {result.stderr.strip() or result.stdout.strip()}")
    print(f"Removed \"{name}\": its entry was deleted from {table}.")
    for blocker in blockers:                        # --force: removed anyway, but say what was left undone
        print(f"  ! {blocker}")
    print(f"  · no file was touched: {inst} is still on disk (delete the directory yourself if wanted)")
    if (inst / REGISTRY_NAME).is_file():
        print(f"  · its own table (workers) was not touched either")
    return 0


# ── Upgrading existing instances ──────────────────────────────

SCRIPT_DIRS = ("runtime", "adapter")        # these two directories belong entirely to the driver: old files not on the list are deleted on upgrade
BACKUP_DIR = Path("local") / "upgrade-backup"   # replaced / deleted old files are kept here (one directory per time)
LOCK_SCRIPT = "get_lock.py"                 # the lock script in the global directory: only it is asked who holds locks
LOCK_TIMEOUT = 20                           # seconds to wait for its answer
SWITCH_MARKER = Path("local") / "adapter-switch"  # used by the runtime at the next wake: switch id, conversation id before the switch
SWITCH_STALE = tuple(Path("local") / name for name in ("hold", "quota.json", "reported"))
INSTANCE_LOCK = Path("local") / "lock"      # the instance lock (held by ③ while running): held during upgrades too, so watch cannot start it
IDENTITY_NEW = "IDENTITY.md.new"            # new identity file generated from the current template: the model syncs it itself
LEGACY_READ = Path("inbox") / "done"        # `inbox/read/` used to be called this: its contents are moved over on upgrade
READ_DIR = Path("inbox") / "read"
NOTICE_NAME = "UPGRADE.md"                  # the notice put into the inbox (`budget: 0`: a note, does not wake)
SECTION_MINE = "\n# 3. "                    # start of the identity file's section 3 heading: from here on it belongs to the model
NOTICE_TEXT = """from: @system
budget: 0
type: note

# Your scripts were upgraded; please sync your identity file yourself

The scripts that drive you (`runtime/`, `adapter/`, `roster.py`, `ops.py` under `.aaio/`) have been replaced with the current version.

Your identity file was not changed for you. A new one generated from the current template is at `.aaio/IDENTITY.md.new`
(name, role, group and masked key are your original ones). Please sync `.aaio/IDENTITY.md` to it:

1. See what changed first: `diff .aaio/IDENTITY.md .aaio/IDENTITY.md.new`
2. Sections 1 and 2: `IDENTITY.md.new` is authoritative.
3. Section 3: keep your own; if you ever added your own things to sections 1 or 2, move them to section 3 or another document.
4. Delete `IDENTITY.md.new` when done.

This is a note, not a task: finish the work at hand first, then do this along the way.
"""


def with_shebang(text: str, python: str) -> str:
    """What a source script should look like with the interpreter init chose (same result as `rewrite_shebang`)."""
    lines = text.split("\n")
    if python and lines and lines[0].startswith("#!"):
        lines[0] = f"#!{python}"
    return "\n".join(lines)


def running_pids(inst: Path) -> list:
    """Does this instance have running processes now: a pid in `local/*.pid` alive with a command line still naming this instance."""
    out = []
    for pid_file in sorted((inst / "local").glob("*.pid")):
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            cmdline = proc_cmdline(pid)
        except (OSError, ValueError):
            continue
        if str(inst) in cmdline:
            out.append(pid)
    return out


def holds_slot(inst: Path, home: Path) -> bool:
    """Does this instance hold a concurrency lock (= running a turn): ask `get_lock.py` in the global directory; no answer counts as no."""
    script = home / LOCK_SCRIPT
    if not script.is_file():
        return False
    try:
        proc = subprocess.run([sys.executable, str(script), "--snapshot", "--json", str(home)],
                              capture_output=True, text=True, timeout=LOCK_TIMEOUT)
        slots = json.loads(proc.stdout.strip().splitlines()[-1])["slots"]
        return any(row.get("held") and row.get("path") == str(inst) for row in slots)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return False


def is_running(inst: Path, home: Path) -> bool:
    """Is it running: holding a concurrency lock, or its processes are visible.

    Both are checked: a manager runs this script inside an instance (in a PID namespace) and cannot see outside processes,
    so only the lock is reliable; outside, the process check also catches the short window "③ started, no lock yet".
    """
    return holds_slot(inst, home) or bool(running_pids(inst))


def registered_name(inst: Path) -> str:
    """What it is called in the table above it (falls back to the deploy directory's name, like recruit's default)."""
    node = read_pointer(inst / MANAGER_POINTER)
    if node is not None:
        for entry in read_entries(node / REGISTRY_NAME):
            if Path(entry["path"]) == inst:
                return str(entry.get("name") or inst.parent.name)
    return inst.parent.name


def group_of_instance(inst: Path, role: str, name: str) -> str:
    """The "group" field of the identity file: a manager's group is itself; a worker's group is the name of its manager."""
    if role == "manager":
        return name
    node = read_pointer(inst / MANAGER_POINTER)
    return registered_name(node) if node is not None and (node / REGISTRY_NAME).is_file() else name


def role_of(inst: Path) -> str:
    """The instance's role: `local/role` says chatbot → chatbot; otherwise having its own table = manager, none = worker."""
    try:
        if (inst / ROLE_POINTER).read_text(encoding="utf-8").strip() == "chatbot":
            return "chatbot"
    except OSError:
        pass
    return "manager" if (inst / REGISTRY_NAME).is_file() else "worker"


def fresh_identity(inst: Path) -> str:
    """The full text of an identity file from the current template, using its **original** name / role / group / key."""
    role = role_of(inst)
    name = registered_name(inst)
    try:
        key = (inst / KEY_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        key = ""
    template = (REPO / "instance" / "runtime" / IDENTITY_FROM.format(role=role)).read_text(encoding="utf-8")
    return (template.replace("{name}", name).replace("{role}", role)
            .replace("{group}", group_of_instance(inst, role, name))
            .replace("{key}", mask_key(key) if key else "(no key)"))


def common_part(text: str) -> str:
    """The identity file before section 3 (sections 1 and 2); the whole text if the section 3 heading is not found."""
    cut = text.find(SECTION_MINE)
    return text if cut < 0 else text[:cut]


def plan_driver(inst: Path, home: Path, adapter: str) -> dict:
    """Which files the target adapter's whole driver set writes and deletes; the instance is not touched."""
    python = installed_python(home)
    write, wanted = {}, set()
    for source_dir, rel_dir, names in copy_plan(adapter) + list(RUNTIME_FROM):
        for name in names:
            source = source_dir / name
            if not source.is_file():
                return {"error": f"the repository is missing {source}"}
            rel = Path(rel_dir) / name
            wanted.add(rel)
            text = source.read_text(encoding="utf-8")
            new = with_shebang(text, python) if text.startswith("#!") else text
            try:
                old = (inst / rel).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                old = None
            if old != new or (new.startswith("#!") and not (inst / rel).stat().st_mode & 0o100):
                write[rel] = new
    remove = []
    for top in SCRIPT_DIRS:                     # old files in these two directories that are no longer on the list
        for path in sorted((inst / top).rglob("*")):
            rel = path.relative_to(inst)
            if path.is_file() and "__pycache__" not in rel.parts and rel not in wanted:
                remove.append(rel)
    return {"write": write, "remove": remove}


def plan_upgrade(inst: Path, home: Path) -> dict:
    """Work out what would change (without doing it); an upgrade does not change the current adapter."""
    adapter = read_pointer_text(inst / ADAPTER_POINTER)
    if not adapter:
        return {"error": f"no {ADAPTER_POINTER} pointer, so its adapter is unknown"}
    if adapter not in adapter_names():
        return {"error": f"it uses `{adapter}`, which the repository no longer has"}
    plan = plan_driver(inst, home, adapter)
    if plan.get("error"):
        return plan
    new_identity = fresh_identity(inst)
    try:
        old_identity = (inst / IDENTITY_NAME).read_text(encoding="utf-8")
    except OSError:
        old_identity = ""
    identity = None if common_part(old_identity) == common_part(new_identity) else new_identity
    if identity is not None:
        try:                                    # the copy from the last upgrade is still there with the same content: already notified, not again
            if (inst / IDENTITY_NEW).read_text(encoding="utf-8") == identity:
                identity = None
        except OSError:
            pass
    legacy = (inst / LEGACY_READ).is_dir()      # the directory with the old name is still there: rename it (if both exist, move the files over)
    missing = [d for d in RUNTIME_DIRS
               if not (inst / d).is_dir() and not (legacy and Path(d) == READ_DIR)]
    if not (inst / HANDOFF_NAME).exists():
        missing.append(HANDOFF_NAME)
    return {**plan, "adapter": adapter, "identity": identity, "missing": missing,
            "legacy_read": legacy}


def move_legacy_read(inst: Path) -> None:
    """`inbox/done/` → `inbox/read/`: rename the whole directory if the new one does not exist yet; otherwise move files one by one.

    Name clashes are not overwritten (left in the old directory); the old directory is deleted only once empty.
    """
    old, new = inst / LEGACY_READ, inst / READ_DIR
    if not new.exists():
        old.rename(new)
        return
    for path in sorted(old.iterdir()):
        if not (new / path.name).exists():
            path.rename(new / path.name)
    try:
        old.rmdir()
    except OSError:
        pass


def _lock_instance(inst: Path, check: bool):
    """Acquire non-blocking exclusive flock on `local/lock`. During `--check`, never create `local/lock` if absent."""
    lock_path = inst / INSTANCE_LOCK
    if check and not lock_path.exists():
        return nullcontext(None)
    lock = lock_path.open("rb" if check else "a+b")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        raise BlockingIOError("instance lock is held") from None
    return lock


def apply_driver_changes(inst: Path, write: dict, remove: list, *, tag: str) -> Path | None:
    """Back up originals, stage replacements, swap atomically, and roll back on `OSError`. Caller holds the instance lock."""
    paths = list(write) + list(remove)
    if not paths:
        return None
    parent = inst / BACKUP_DIR
    parent.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix=time.strftime(f"%Y%m%d-%H%M%S-{tag}-"), dir=parent))
    with tempfile.TemporaryDirectory(prefix=f".{tag}-", dir=inst / "local") as staging:
        stage = Path(staging)
        original = set()
        for rel in paths:
            if (inst / rel).is_file():
                (backup / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(inst / rel, backup / rel)
                original.add(rel)
            for root in (stage, inst):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
            if rel in write:
                path = stage / rel
                path.write_text(write[rel], encoding="utf-8")
                path.chmod(0o755 if write[rel].startswith("#!") else 0o644)
        try:
            done = []
            for rel in paths:
                if rel in write:
                    os.replace(stage / rel, inst / rel)
                else:
                    (inst / rel).unlink(missing_ok=True)
                done.append(rel)
        except OSError:
            for rel in reversed(done):
                if rel in original:
                    shutil.copy2(backup / rel, stage / rel)
                    os.replace(stage / rel, inst / rel)
                else:
                    (inst / rel).unlink(missing_ok=True)
            raise
    if not original:
        shutil.rmtree(backup, ignore_errors=True)
        return None
    return backup


def upgrade_instance(inst: Path, home: Path, check: bool) -> tuple:
    """Upgrade one instance → `(result, a few lines of notes)`; result is `upgraded` / `current` / `running` / `failed`."""
    if not (inst / IDENTITY_NAME).is_file() or not (inst / "local").is_dir():
        return "failed", [f"does not look like an instance (no {IDENTITY_NAME} or local/)"]
    # --check must stay strictly read-only: avoid holds_slot() (which runs get_lock.py and reconciles locks.state).
    busy = bool(running_pids(inst)) if check else is_running(inst, home)
    if busy:
        return "running", ["running, left alone (upgrade after this turn ends)"]
    try:
        lock_cm = _lock_instance(inst, check)
    except BlockingIOError:
        return "running", ["the instance lock is held (a tick is running), left alone"]
    with lock_cm:
        plan = plan_upgrade(inst, home)
        if plan.get("error"):
            return "failed", [plan["error"]]
        notes = ([f"replace: {rel}" for rel in sorted(plan["write"])]
                 + [f"delete: {rel} (no longer on the list)" for rel in plan["remove"]]
                 + [f"add: {name}" for name in plan["missing"]]
                 + ([f"rename: {LEGACY_READ}/ → {READ_DIR}/"]
                    if plan["legacy_read"] else []))
        key = inst / KEY_NAME
        private = [(inst, 0o700)]
        if key.is_file() and not (inst / "local").is_symlink() and not key.is_symlink() and key.stat().st_nlink == 1:
            private.append((key, 0o600))
        tighten = [(path, mode) for path, mode in private if path.stat().st_mode & 0o077]
        if tighten:
            notes.append("tighten permissions of the instance directory or key to the owner only")
        chatbot = role_of(inst) == "chatbot"
        if plan["identity"] is not None:
            notes.append("identity text changed: replaced directly (a chatbot's identity file is not shown to the model)" if chatbot else
                         f"identity template changed: put a {IDENTITY_NEW} and a notice {NOTICE_NAME} in the inbox (the model syncs it itself)")
        if not notes:
            return "current", []
        if check:
            return "upgraded", notes
        for path, mode in tighten:
            path.chmod(mode)
        backup = apply_driver_changes(inst, plan["write"], plan["remove"], tag="upgrade")
        if plan["legacy_read"]:
            move_legacy_read(inst)
        for name in plan["missing"]:
            if name == HANDOFF_NAME:
                (inst / name).touch()
            else:
                (inst / name).mkdir(parents=True, exist_ok=True)
        if plan["identity"] is not None and chatbot:           # chatbot: the model does not read it; replace directly, no notice in the inbox
            (inst / IDENTITY_NAME).write_text(plan["identity"], encoding="utf-8")
        elif plan["identity"] is not None:
            (inst / IDENTITY_NEW).write_text(plan["identity"], encoding="utf-8")
            (inst / "inbox").mkdir(exist_ok=True)
            (inst / "inbox" / NOTICE_NAME).write_text(NOTICE_TEXT, encoding="utf-8")
        if backup is not None and backup.is_dir():
            notes.append(f"old files kept in {backup.relative_to(inst)}")
        return "upgraded", notes


def switch_config(blocks: dict, adapter: str, old_adapter: str, old_config: str, config: str) -> str:
    """When switching adapter, do not guess unmarked blocks, nor take the first of several candidates."""
    if config:
        if config not in blocks:
            raise ValueError(f"the global config.toml has no [{config}]")
        if blocks[config] not in ("", adapter):
            raise ValueError(f"[{config}] is for {blocks[config]}, not for {adapter}"
                             f" (to switch both, add --adapter {blocks[config]})")
        return config
    if old_adapter == adapter and old_config in blocks and blocks[old_config] in ("", adapter):
        return old_config
    candidates = [name for name, target in blocks.items() if target == adapter]
    if len(candidates) == 1:
        return candidates[0]
    detail = ", ".join(f"[{b}]" for b in candidates) or "no block explicitly marked for it"
    raise ValueError(f"cannot determine the config for {adapter} automatically ({detail}); specify it with --config")


def apply_switch(inst: Path, write: dict, remove: list) -> Path:
    """Prepare and back up all files first, then replace them one by one atomically; roll back on ordinary I/O failures. The caller holds the instance lock."""
    return apply_driver_changes(inst, write, remove, tag="switch")


def switch_selection(inst: Path, home: Path, wanted_adapter: str, wanted_config: str) -> tuple:
    old_adapter = read_pointer_text(inst / ADAPTER_POINTER)
    adapter = wanted_adapter or old_adapter
    if adapter not in adapter_names():
        choices = ", ".join(adapter_names())
        raise ValueError(f"unknown adapter: {adapter or '(empty)'} (known: {choices})")
    blocks = config_blocks(home)
    old_config = read_pointer_text(inst / CONFIG_POINTER) or next(iter(blocks), "")
    config = switch_config(blocks, adapter, old_adapter, old_config, wanted_config)
    return old_adapter, old_config, adapter, config


def switch_instance(inst: Path, home: Path, wanted_adapter: str, wanted_config: str, check: bool) -> int:
    pointer = read_pointer(inst / POINTER)
    if not (inst / IDENTITY_NAME).is_file() or pointer is None or pointer.resolve() != home.resolve():
        print(f"not an instance under {home} (check the path and --home): {inst}", file=sys.stderr)
        return 1
    try:
        # The instance lock is authoritative. --check does not ask the global lock pool, which would reconcile and write to disk.
        if running_pids(inst):
            raise ValueError("running, left alone (switch after this turn ends)")
        name = registered_name(inst)
        if not (inst / INSTANCE_LOCK).exists():  # an instance that never ran: bad arguments / no change need not create an instance lock
            oh, oc, nh, nc = switch_selection(inst, home, wanted_adapter, wanted_config)
            if (oh, oc) == (nh, nc):
                print(f"{name}: already uses {nh} [{nc}], left alone")
                return 0
        try:
            lock_cm = _lock_instance(inst, check)
        except BlockingIOError:
            raise ValueError("the instance lock is held, left alone (switch after this tick ends)") from None
        with lock_cm:
            if any((inst / "local").glob("*.abort")):
                raise ValueError("the old adapter still has cleanup notes pending; switch after the runtime has cleaned up")
            old_adapter, old_config, adapter, config = switch_selection(inst, home, wanted_adapter, wanted_config)
            if (adapter, config) == (old_adapter, old_config):
                print(f"{name}: already uses {adapter} [{config}], left alone")
                return 0
            plan = plan_driver(inst, home, adapter)
            if plan.get("error"):
                raise ValueError(plan["error"])
            write, remove = plan["write"], plan["remove"]
            # Switched again before any wake: still judge unfinished work from the earliest conversation.
            marker = inst / SWITCH_MARKER
            old_switch = {}
            if marker.is_file():
                old_switch = json.loads(marker.read_text(encoding="utf-8"))
                if not isinstance(old_switch, dict) or not isinstance(old_switch.get("session"), str):
                    raise ValueError(f"{SWITCH_MARKER} is corrupt")
            source = old_switch.get("session", read_pointer_text(inst / "local" / "session"))
            ticket = {"id": uuid.uuid4().hex, "session": source}
            write.update({ADAPTER_POINTER: adapter + "\n", CONFIG_POINTER: config + "\n",
                          SWITCH_MARKER: json.dumps(ticket) + "\n"})
            remove += [p for p in SWITCH_STALE if (inst / p).is_file()]
            print(f"{name}: {'would switch' if check else 'switched'} "
                  f"{old_adapter or 'unspecified'} [{old_config or 'none'}] → {adapter} [{config}]")
            for rel in write:
                print(f"  · replace: {rel}")
            for rel in remove:
                print(f"  · delete: {rel}")
            warn_requires(adapter)
            if check:
                print("(--check: no file was touched.)")
            else:
                backup = apply_switch(inst, write, remove)
                print(f"  · old files kept in {backup.relative_to(inst)}; a new conversation starts the next time there is work.")
            return 0
    except (OSError, ValueError) as e:
        print(f"switch failed: {e}", file=sys.stderr)
        return 1


def tree_instances(home: Path) -> list:
    """Every instance in the tree: `[(name, directory), …]`, walking down from the root table level by level (same walk as watch)."""
    out, queue, seen = [], [(home / REGISTRY_NAME, 0)], set()
    while queue:
        table, depth = queue.pop(0)
        resolved = table.resolve()
        if depth > MAX_DEPTH or resolved in seen or not table.is_file():
            continue
        seen.add(resolved)
        for entry in read_entries(table):
            path = Path(entry["path"])
            out.append((str(entry.get("name") or path.parent.name), path))
            if (path / REGISTRY_NAME).is_file():
                queue.append((path / REGISTRY_NAME, depth + 1))
    return out


UPGRADE_WORDS = {"upgraded": "upgraded", "current": "up to date", "running": "skipped", "failed": "not upgraded"}
CHECK_WORDS = dict(UPGRADE_WORDS, upgraded="would upgrade")


def stale_home(home: Path) -> list:
    """Which scripts in the global directory differ from the repository (that is init's job; a reminder before upgrading instances)."""
    out = []
    for name in ("get_lock.py", "watch.py"):
        try:
            mine = (HERE / name).read_text(encoding="utf-8").split("\n", 1)[-1]
            theirs = (home / name).read_text(encoding="utf-8").split("\n", 1)[-1]
        except OSError:
            out.append(name)
            continue
        if mine != theirs:
            out.append(name)
    return out


def upgrade(targets: list, home: Path, check: bool) -> int:
    """Upgrade these instances, one result line each; exit 1 if any were skipped / failed."""
    stale = stale_home(home)
    if stale:
        print(f"Note: {', '.join(stale)} in the global directory ({home}) are not the repository's current version — "
              f"run `init.py` once so instances and global scripts match.")
    words = CHECK_WORDS if check else UPGRADE_WORDS
    bad = 0
    for name, inst in targets:
        result, notes = upgrade_instance(inst, home, check)
        bad += result in ("running", "failed")
        head = f"{name}: {words[result]}"
        if result in ("running", "failed") and notes:
            head += f" — {notes[0]}"
            notes = notes[1:]
        print(head + f" ({inst})")
        for note in notes:
            print(f"  · {note}")
    if check:
        print("(--check: no file was touched.)")
    return 1 if bad else 0


# ── Command line ─────────────────────────────────────────────────────

USAGE = ("recruit.py <path> [--role <manager|worker|chatbot>] [--group <group>] [--parent <name>]\n"
         "           [--name <name>] [--description <text>] [--adapter <adapter>]\n"
         "           [--config <block>] [--home <dir>]\n"
         "recruit.py --remove <path> [--force] [--home <dir>]\n"
         "recruit.py --upgrade <path> | --all [--check] [--home <dir>]\n"
         "recruit.py --switch <path> [--adapter <adapter>] [--config <block>] [--check] [--home <dir>]")

HELP_TEXT = """
Create, remove, upgrade or switch instances. An instance is <path>/.aaio/ (identity, notes, inbox, logs); the
coding CLI it uses works in <path>.

create:  recruit.py <path> [options]
  --role <r>          manager (default): has its own group table; worker: belongs to a manager's group;
                      chatbot: plain Q&A — messages arrive as chat, no team instructions (read replies with ops.py logs)
  --group <manager>   for a worker / chatbot: the manager whose group it joins (required for them)
  --parent <manager>  for a manager: put it under this manager (default: top level)
  --name <name>       instance name, unique in the whole tree (default: the last part of <path>)
  --description <t>   one line shown in the registry and the observer
  --adapter <a>       which coding CLI to use (default: the same as the manager above; top level: pi)
  --config <block>    which [block] of <global dir>/config.toml to use (`2` = `config2`; default: as above, or the
                      first block marked for the adapter)
  --home <dir>        global directory (default: the same one init.py would pick)

  --remove <path> [--force]   deregister (files stay on disk); refuses while it has unfinished work unless --force
  --upgrade <path> | --all    refresh deployed instance scripts to this repository's version (running ones are
                              skipped); IDENTITY.md is not overwritten: the instance gets IDENTITY.md.new to merge
  --switch <path> [--adapter <a>] [--config <block>]   change the CLI and/or config block of an instance
  --check                     with --upgrade / --switch: show what would change, touch nothing
  -h, --help                  show this help

examples:
  recruit.py ~/work/app                               # a top-level manager
  recruit.py ~/work/app/tests --role worker --group app
  recruit.py --switch ~/work/app --adapter claude
  recruit.py --upgrade --all --check

A new group starts with waking off: its manager runs `./.aaio/ops.py scan on` (or use the switch in the observer)."""
HELP = f"usage: {USAGE}\n" + HELP_TEXT


def _die(msg: str) -> int:
    """One line of reason + one line of usage, exit 2."""
    print(msg, file=sys.stderr)
    print(f"usage: {USAGE}", file=sys.stderr)
    return 2


def parse_args(argv: list, value_opts=(), flag_opts=()):
    """Common parsing (argv without the program name): returns (options, positional arguments).
    Accepts -h/--help (prints USAGE, exit 0); unknown options / missing values / repeats all give one usage line, exit 2."""
    opts, pos, i = {}, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(HELP)
            sys.exit(0)
        elif a in flag_opts:
            if a in opts:
                sys.exit(_die(f"{a} given more than once"))
            opts[a] = True
            i += 1
        elif a in value_opts:
            if a in opts:
                sys.exit(_die(f"{a} given more than once"))
            if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                sys.exit(_die(f"{a} needs a value"))
            opts[a] = argv[i + 1]
            i += 2
        elif a.startswith("-") and a != "-":
            sys.exit(_die(f"unknown option: {a}"))
        else:
            pos.append(a)
            i += 1
    return opts, pos


def create_instance(target: Path, home: Path, given: dict) -> int:
    """Create a new instance under `target/.aaio/` and register it in the appropriate registry table."""
    role = given.get("role", "manager")
    if role not in ROLES:
        sys.exit(f"--role must be one of {' / '.join(ROLES)}")
    name = given.get("name") or target.name
    if bad := validate_name(name):
        sys.exit(bad)
    description = given.get("description", "")

    if not (home / REGISTRY_NAME).is_file():
        print(f"The global directory is not complete ({home}):\n")
        subprocess.run([sys.executable, str(HERE / "init.py"), "--home", str(home), "--check"])
        sys.exit("\nRun `./init.py` to set up the global directory first, then recruit.")

    existing = find_instances(home, name)
    if existing:
        sys.exit(f"the registry tree already has an instance named {name} ({existing[0]}); names must be unique")

    # Workers follow the instance above by default: find "the instance above" first; reused below when deciding "which table"
    owner = None
    if role in ("worker", "chatbot") and given.get("group"):
        owner = find_instance(home, given["group"])
    elif "parent" in given:
        owner = find_instance(home, given["parent"])

    # Which adapter and block: explicit > same as the instance above > only a top level with nobody to follow uses the default / picks by mark
    upper_cfg = own_config(owner)
    adapter = str(given.get("adapter") or "").strip()
    if not adapter:
        adapter = str(upper_cfg.get("adapter") or "").strip() or ADAPTER_DEFAULT
        if upper_cfg.get("adapter"):
            print(f"(no --adapter: following the instance above with `{adapter}`)")
    adapter_manifest(adapter)         # unknown adapter: stop now (do not create half an instance)

    # Follow the instance above to the same block — **only if that block is also for this adapter**. With an explicitly
    # different adapter, reusing it would hit "this block is marked for another adapter" below (found while writing that test).
    blocks = config_blocks(home)                     # {block name: adapter it is marked for ("" = anyone)}
    config = block_name(given.get("config"))
    inherited_block = str(upper_cfg.get("config") or "").strip()
    if not config and inherited_block and blocks.get(inherited_block, "") in ("", adapter):
        config = inherited_block
        print(f"(no --config: following the instance above with [{config}])")

    # **Check the block now**: a missing block, or one marked for another adapter, would silently give an empty config / the wrong model at runtime
    if config:
        if config not in blocks:
            sys.exit(f"the global config.toml has no [{config}] block"
                     f" (there are: {', '.join(blocks) if blocks else 'none'}).\n"
                     f"Either add that block first ({home / CONFIG_NAME}), or drop --config and let recruit pick.")
        mark = blocks[config]
        if mark and mark != adapter:
            sys.exit(f"[{config}] is marked `adapter = \"{mark}\"` (for {mark}), "
                     f"but you are creating a {adapter} instance.\n"
                     f"Use another block (there are: {', '.join(blocks)}), "
                     f"or drop --config and let recruit pick a {adapter} block.")
    else:
        config = pick_block(blocks, adapter)         # pick this adapter's block by mark (not blindly the first one)
        if config:
            print(f"(no --config: picked [{config}] by its mark"
                  f"{' (it is unmarked, anyone may use it)' if not blocks[config] else ''})")
        elif blocks:
            marks = ", ".join(f"{n}→{m}" for n, m in blocks.items())
            print(f"Note: every block in the global config.toml is marked for another adapter ({marks}); "
                  f"none is for {adapter} — the instance will select the first block [{next(iter(blocks))}]. "
                  f"Add a block marked `adapter = \"{adapter}\"`, or specify one with --config.")
        else:
            print(f"Note: {home / CONFIG_NAME} has no [configN] block yet — the instance will find no config even once created.")

    inst = target / INSTANCE_DIR
    if inst.exists():
        sys.exit(f"{inst} already exists and looks like an instance; not overwriting (move it away to start over).")
    warn_requires(adapter)            # external commands this adapter needs missing? warn once

    # Who is above and which table gets the entry
    if role == "chatbot":               # chatbot: under some manager (--group), or top level if none; no table of its own
        if "parent" in given:
            sys.exit("put a chatbot under a manager with `--group <name>`; for the top level give neither")
        group_name = given.get("group") or name
        if given.get("group"):
            owner = owner or find_instance(home, given["group"])
            if owner is None or not (owner / REGISTRY_NAME).is_file():
                sys.exit(f"the tree has no manager named {given['group']}; nothing created")
            table, upper, upper_note = owner / REGISTRY_NAME, owner, f"chatbot: into {given['group']}'s table"
        else:
            table, upper, upper_note = home / REGISTRY_NAME, home, "chatbot: top level, into the global table"
        make_table = False
    elif role == "worker":
        group = given.get("group")
        if not group:
            sys.exit("creating a worker needs `--group <group>`")
        group_name = group
        owner = owner or find_instance(home, group)
        if owner is None:
            sys.exit(f"the tree has no group/manager named {group}; nothing created")
        table, upper, upper_note = owner / REGISTRY_NAME, owner, f"worker: into {group}'s table"
        make_table = False
    elif "parent" in given:
        group_name = name
        owner = owner or find_instance(home, given["parent"])
        if owner is None:
            sys.exit(f"the tree has no manager named {given['parent']}; nothing created")
        table = owner / REGISTRY_NAME
        upper, upper_note, make_table = owner, f"manager: into {given['parent']}'s table", True
    else:
        group_name = name
        table, upper, upper_note, make_table = home / REGISTRY_NAME, home, "top-level manager: into the global table", True

    inst.mkdir(mode=0o700, parents=True)
    copied = copy_template(inst, adapter, role, installed_python(home))
    for rel in RUNTIME_DIRS:
        (inst / rel).mkdir(parents=True, exist_ok=True)
    (inst / HANDOFF_NAME).touch()                         # section 3 of the identity file tells it to read this: start with an empty one
    write_pointer(inst / POINTER, home)
    write_pointer(inst / MANAGER_POINTER, upper)
    write_pointer(inst / WORKDIR_POINTER, target)
    write_pointer(inst / ADAPTER_POINTER, adapter)        # which adapter I am
    if role == "chatbot":
        write_pointer(inst / ROLE_POINTER, "chatbot")     # ③ / roster / upgrade recognize a chatbot by this
    if config:
        write_pointer(inst / CONFIG_POINTER, config)      # which global block to use (not written if empty = first block)
    key = make_key()
    with (inst / KEY_NAME).open("x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(key + "\n")
    write_identity(inst, key, name, role, group_name)
    if make_table and not (inst / REGISTRY_NAME).is_file():
        (inst / REGISTRY_NAME).write_text(TABLE_HEADER, encoding="utf-8")
    register(home, table, name, inst, description, role)

    print("  · Privacy: exclude .aaio/ from version control (it holds the key, messages and logs).")
    print(f"Instance {name} created ({role}): {inst}")
    print(f"  · copied {copied} files from runtime/ and adapter/{adapter}/, created {', '.join(RUNTIME_DIRS)}")
    print(f"  · config block: {config or '(empty = first global block)'}"
          f"{'' if config or blocks else ' (note: the global config.toml has no blocks at all)'}")
    print(f"  · {upper_note}")
    print(f"  · {POINTER} → {home}; {MANAGER_POINTER} → {upper}; {WORKDIR_POINTER} → {target}")
    print(f"  · {ADAPTER_POINTER} → {adapter}; {CONFIG_POINTER} → {config or '(empty = first global block)'}")
    print(f"  · startup key: {KEY_NAME} (masked in the identity file; only the first wake message of a new conversation carries the full key)")
    print(f"  · registered in: {table}")
    print(f"\nTry sending it a message: echo hello > {inst}/inbox/0001.md")
    try:
        group_on = tomllib.loads(table.read_text(encoding="utf-8")).get("scan") is True
    except (OSError, tomllib.TOMLDecodeError):
        group_on = True
    if not group_on:
        print(f"Waking for its group is off ({table}): the group's manager runs `./.aaio/ops.py scan on`"
              f" in its workspace, or turn the group on in the observer.")
    return 0


def main(argv: list) -> int:
    if any(a in ("-h", "--help") for a in argv[1:]):  # every entry point accepts -h / --help: print help, exit 0
        print(HELP)
        print(f"Adapters in the repository: {', '.join(adapter_names()) or 'none'}")
        return 0
    opts, pos = parse_args(argv[1:], value_opts=VALUE_OPTIONS,
                           flag_opts=("--remove", "--force", "--upgrade", "--switch", "--all", "--check"))
    given = {k[2:]: v for k, v in opts.items()}
    force = given.pop("force", False)
    if force and "remove" not in given:
        sys.exit(_die("--force only goes with --remove"))
    upgrading, switching, everyone, check = (given.pop(k, False) for k in ("upgrade", "switch", "all", "check"))
    if (everyone and not upgrading) or (check and not (upgrading or switching)):
        sys.exit(_die("--all only goes with --upgrade; --check only with --upgrade or --switch"))
    if switching:
        extra = [f"--{k}" for k in given if k not in ("home", "adapter", "config")]
        if extra or upgrading:
            sys.exit(_die(f"--switch does not accept: {', '.join(extra + (['--upgrade'] if upgrading else []))}"))
        adapter, config = given.get("adapter", "").strip(), block_name(given.get("config"))
        if len(pos) != 1 or not (adapter or config):
            sys.exit(_die("--switch needs an instance path and at least --adapter or --config"))
        target = Path(pos[0]).expanduser().resolve()
        inst = target if target.name == INSTANCE_DIR else target / INSTANCE_DIR
        home = (Path(given["home"]).expanduser().resolve() if "home" in given
                else read_pointer(inst / POINTER) or DEFAULT_HOME)
        return switch_instance(inst, home, adapter, config, check)
    if upgrading:
        extra = [f"--{k}" for k in given if k != "home"]
        if extra:
            sys.exit(_die(f"--upgrade does not accept: {', '.join(extra)} (an upgrade does not change name / role / adapter / config block)"))
        home = Path(given["home"]).expanduser().resolve() if "home" in given else DEFAULT_HOME
        if everyone:
            if pos:
                sys.exit(_die("--all is the whole tree; do not give a path as well"))
            if not (home / REGISTRY_NAME).is_file():
                sys.exit(f"the global directory has no {REGISTRY_NAME} ({home}): run `init.py` first, or point --home at the right place.")
            return upgrade(tree_instances(home), home, check)
        if len(pos) != 1:
            sys.exit(_die("--upgrade needs an instance path (or --all)"))
        target = Path(pos[0]).expanduser().resolve()
        inst = target if target.name == INSTANCE_DIR else target / INSTANCE_DIR
        return upgrade([(registered_name(inst), inst)], home, check)
    if given.pop("remove", False):
        if len(pos) != 1:
            sys.exit(_die("--remove needs an instance path"))
        home = Path(given["home"]).expanduser().resolve() if "home" in given else DEFAULT_HOME
        return remove_instance(Path(pos[0]).expanduser().resolve(), home, force)
    if len(pos) != 1:
        sys.exit(_die("an instance path is required" if not pos else f"too many arguments: {' '.join(pos[1:])}"))
    target = Path(pos[0]).expanduser().resolve()
    home = Path(given["home"]).expanduser().resolve() if "home" in given else DEFAULT_HOME
    return create_instance(target, home, given)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
