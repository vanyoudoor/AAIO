#!/usr/bin/env python3
"""init.py [--home <global dir>] [--bin <entry dir>] [--check] — what to do on first start.

Creates the global dir and its contents: the registry tree root, the provider config (installed as is from the repo
root's `config.toml`), and scripts installed into the global dir (registry read/write, lock dispatcher, watcher). Also:

  · **self-rescue**: if started by an old interpreter (system python3 is often still 3.10), switch to a ≥3.11 one and
    rerun; this file and the repo's scripts use `tomllib`. That is why the interpreter-finding functions sit at the top.
  · **pick the interpreter**: choose a ≥3.11 interpreter and create a `bin/python` link to it in the global dir.
    Everything installed (scripts in the global dir, entries, scripts recruit copies into instances) has this link as
    its shebang; switching interpreters later only needs init to rerun (changing this one link), no file is rewritten.
    **Repo sources are not modified** (automatic placement writes a local pointer): sources all use `#!/usr/bin/env python3`.
  · **check dependencies**: python ≥ 3.11 (for `tomllib`), plus the commands each adapter needs (listed as `requires`
    in its `adapter/<name>/MANIFEST.toml`, e.g. the claude adapter needs `claude`).
    Anything missing is only **reported**, never installed.
  · **place entries**: put a few executable entries in `--bin` (default `~/.local/bin`) that point at this repo and use
    a ≥3.11 interpreter; then `recruit.py <path>` and `observer.py` work directly, without `python3 path`.

    init.py                    # create (if present: refresh scripts, leave config alone)
    init.py --check            # check only; list what is missing, exit code 1

Global dir: `--home` / `AAIO_HOME` first; otherwise the first **writable** one from the candidate list
(`~/.aaio-home` → `$XDG_DATA_HOME/aaio` → `<repo>/.aaio-home` → `~/.cache/aaio-home`),
and the choice is written to the **repo-root pointer `.aaio-home-path`**; other scripts find the global dir by it.
"""
import glob
import tempfile
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# ── self-rescue: when started by an old interpreter, switch to a new enough one first──────────────────
#
# Below, this file does `import tomllib`, which exists only from 3.11; system python3 is often still 3.10 (Ubuntu 22.04
# is). `#!/usr/bin/env python3` would die right at the import. So this part must come **before any 3.11+ import**:
# rerun on a new enough interpreter first. That is also why the three interpreter-finding functions moved up here.

MIN_PYTHON = (3, 11)                   # this project uses tomllib (3.11+)


def python_ok(exe: str) -> bool:
    """Can this interpreter run the project (>= 3.11, has tomllib)?"""
    try:
        return subprocess.run([exe, "-c", "import tomllib"], capture_output=True).returncode == 0
    except OSError:
        return False


def python_candidates() -> list:
    """Besides PATH, >=3.11 interpreters often hide here (uv / pyenv / versioned system ones)."""
    found = []
    for pattern in ("~/.local/share/uv/python/*/bin/python3.*",
                    "~/.pyenv/versions/*/bin/python3.*",
                    "/usr/local/bin/python3.*", "/usr/bin/python3.*"):
        found += sorted(glob.glob(str(Path(pattern).expanduser())), reverse=True)
    return found


def find_python() -> str:
    """Find a >= 3.11 interpreter: the one running init if it is enough, otherwise search PATH and the usual places."""
    seen = []
    for cand in [sys.executable, shutil.which("python3"), shutil.which("python"),
                 *python_candidates(), "python3.13", "python3.12", "python3.11"]:
        exe = cand if cand and os.path.isabs(cand) else (shutil.which(cand) if cand else None)
        if exe and exe not in seen:
            seen.append(exe)
            if python_ok(exe):
                return exe
    return ""


def self_rescue() -> None:
    """If this interpreter is too old, switch to a new enough one and rerun in place (replaces the process; does not return).

    Acts only below MIN_PYTHON; does nothing when new enough. If none is found, **say so clearly and exit 1**:
    going on would only raise an unreadable ImportError at `import tomllib`.

    The note goes to stderr: the rerun's normal output is unchanged, but this line must not mix into stdout, which some callers use as data.
    """
    if sys.version_info >= MIN_PYTHON:
        return
    exe = find_python()
    if not exe:
        sys.exit(f"init.py needs Python {'.'.join(map(str, MIN_PYTHON))}+ (it uses tomllib); "
                 f"none found in PATH, uv or pyenv.\n"
                 f"Install one first: `uv python install 3.13` (or python3.11+ via pyenv / apt), then run again.")
    print(f"(self-rescue: {sys.executable} is too old; rerunning with {exe})", file=sys.stderr)
    os.execv(exe, [exe, *sys.argv])


self_rescue()

import tomllib                            # noqa: E402 self-rescue ran above: reaching this line means >= 3.11

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
ADAPTER_DIR = REPO / "adapters"           # one subdir per adapter, with a MANIFEST.toml
MANIFEST_NAME = "MANIFEST.toml"
MANAGER_FROM = ("get_lock.py", "watch.py")   # manager-side scripts installed into the global dir
RETIRED = {"registry.py": '"""registry.py <registry.toml>'}   # once installed into the global dir; removed if it is ours (by its docstring)
RESERVED_NAME = "reserved.toml"         # reserved locks (lives in the lock pool dir; read by get_lock.py)
RESERVED_TEMPLATE = """\
# Reserved locks: keep one concurrency lock for one group / one instance only (read by get_lock.py; init never overwrites it).
# Keys are lock file names; values need a prefix, since group and instance names may collide:
#
#   "6.lock" = "group:librarians"       # this group shares this one
#   "5.lock" = "instance:main-researcher"   # for this one instance only
#
# A reserved lock is unavailable to others; malformed entries (no prefix) are ignored. Check with `get_lock.py --snapshot` afterwards.
"""
SLOTS_DIR = "slots"                     # concurrency lock pool: each *.lock under it is a slot
SLOT_COUNT = 7                          # how many slots to create the first time (add or delete the files to change it)

# ── knobs ─────────────────────────────────────────────────────────────

HOME_ENV = "AAIO_HOME"             # overrides the global dir: takes precedence over the pointer below
HOME_POINTER = REPO / ".aaio-home-path"   # repo root: one line = the chosen global dir (written only on automatic choice)
REGISTRY_NAME = "registry.toml"        # root of the registry tree
CONFIG_NAME = "config.toml"            # provider settings: only the provider client reads it
CONFIG_TEMPLATE = REPO / CONFIG_NAME   # template for the global config.toml: it lives at the repo root (one source of truth; do not copy it)


def pointer_home():
    """The global dir written in the repo-root pointer file; None if absent."""
    try:
        text = HOME_POINTER.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return Path(text).expanduser() if text else None


def default_home() -> Path:
    """Default global dir (creates nothing): `AAIO_HOME` → repo-root pointer → `~/.aaio-home`."""
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env).expanduser()
    p = pointer_home()
    return p if p is not None else Path.home() / ".aaio-home"


def home_candidates() -> list:
    """Candidates tried in order on automatic choice (the first that can be created and written); error only if none works."""
    xdg = os.environ.get("XDG_DATA_HOME")
    data = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return [
        Path.home() / ".aaio-home",
        data / "aaio",
        REPO / ".aaio-home",
        Path.home() / ".cache" / "aaio-home",
    ]


def writable_dir(path: Path) -> bool:
    """Can it be created (if needed) and written? Failing either counts as no; never raises."""
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError:
        return False
    return True


def pick_home() -> Path:
    """Pick one when neither --home nor AAIO_HOME is given: an existing pointer first, then the first usable candidate."""
    p = pointer_home()
    if p is not None and writable_dir(p):
        return p
    for cand in home_candidates():
        if writable_dir(cand):
            return cand
    sys.exit("cannot create the global dir: no candidate location is writable:\n  "
             + "\n  ".join(str(c) for c in home_candidates())
             + "\nPoint at a writable place with `--home <dir>` or `export AAIO_HOME=<dir>`.")


def write_pointer(home: Path) -> None:
    """Write the chosen global dir into the repo-root pointer (other scripts find home by it). If it cannot be written, warn and go on."""
    try:
        HOME_POINTER.write_text(str(home.resolve()) + "\n", encoding="utf-8")
        print(f"  · pointer: {HOME_POINTER} → {home}")
    except OSError as e:
        print(f"  ! cannot write the pointer ({e}): put `export AAIO_HOME={home}` in your shell config "
              f"so other scripts can find this global dir")


def config_template() -> str:
    """Read the config template (the `config.toml` at the repo root); `init` installs it into the global dir **as is**."""
    try:
        return CONFIG_TEMPLATE.read_text(encoding="utf-8")
    except OSError as e:
        sys.exit(f"cannot read the config template {CONFIG_TEMPLATE}: {e}\n"
                 f"The config template ships with the repo; if it is missing, this copy of the repo is incomplete.")

OK = "ok"
MISSING = "missing"
OPTIONAL = "optional"

DEFAULT_BIN = Path(os.environ.get("AAIO_BIN") or (Path.home() / ".local" / "bin"))
# entries placed in `--bin` (name → target script): run by name, without a path or python3
BIN_ENTRIES = (
    ("init.py", HERE / "init.py"),
    ("recruit.py", HERE / "recruit.py"),
    ("uninstall.py", HERE / "uninstall.py"),
    ("watch.py", HERE / "watch.py"),
    ("observer.py", REPO / "observer" / "observer.py"),
    ("serve.py", REPO / "observer" / "ui" / "serve.py"),
)
# Second line of a wrapper we wrote (entries of the pre-AAIO install are handled by the one-time migration).
ENTRY_MARKS = ("# AAIO entry",)
BIN_WRAPPER = """#!/bin/sh
# AAIO entry (generated by init.py): points at this repo, runs with a >=3.11 interpreter.
# AAIO home: {home}
exec "{python}" "{script}" "$@"
"""
# entries placed in the **global dir**: a manager in an instance must be able to recruit by itself, and all it has is the
# `.aaio/local/home` clue; entries in PATH are unreliable. With these here, `./<global dir>/recruit.py` always exists.
HOME_ENTRIES = (("recruit.py", HERE / "recruit.py"),)


def adapter_specs() -> list:
    """Every adapter in the repo: `[(dir, manifest), …]`, the subdirs that have a MANIFEST.toml."""
    out = []
    for path in sorted(ADAPTER_DIR.glob(f"*/{MANIFEST_NAME}")):
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as e:
            sys.exit(f"cannot read adapter manifest {path}: {e}")
        out.append((path.parent, data))
    return out


def install_sources() -> list:
    """Scripts to install into the global dir: `[(source file, installed name), …]`.

    Each adapter's global scripts are given by its own manifest's `global` (none of the current ones has any);
    registry / limits / waking are manager-side and fixed here. **Same names clash**: if two adapters want the same name,
    error out rather than silently overwriting one.
    """
    out, seen = [], {}
    for root, spec in adapter_specs():
        for name in spec.get("global") or []:
            name = Path(str(name)).name
            if name in seen:
                sys.exit(f"cannot install into the global dir: two adapters both want {name} ({seen[name]} and {root.name})")
            seen[name] = root.name
            out.append((root / name, name))
    out += [(HERE / name, name) for name in MANAGER_FROM]
    return out


def rewrite_shebang(path: Path, python: str) -> None:
    """Replace the script's first-line shebang with the given interpreter.

    Copied-out scripts must not use `#!/usr/bin/env python3`: that dies on machines whose system python3 is too old
    (the project needs `tomllib`). Use the interpreter link in the global dir instead. Only installed copies change, never the repo.
    """
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except OSError:
        return
    if lines and lines[0].startswith("#!"):
        lines[0] = f"#!{python}"
        path.write_text("\n".join(lines), encoding="utf-8")
        path.chmod(path.stat().st_mode | 0o100)  # ZIP extractors can drop owner execute permission


# ── interpreter link──────────────────────────────────────────────
#
# Formerly init rewrote the shebang of every script **in the repo** to the interpreter's absolute path: sources
# changed, git showed diffs, the dev copy and the release drifted apart, and a new machine / interpreter broke them all.
# Now the reverse: the repo keeps `#!/usr/bin/env python3`; init only places a `bin/python` link in the global dir, and installed copies point at it.

PY_LINK = Path("bin") / "python"         # that link in the global dir (relative to the global dir)


def install_python_link(home: Path, python: str) -> str:
    """Create / refresh `bin/python` → `python` in the global dir; return the path installed shebangs should use.

    Atomic replace (temp link, then rename), so running scripts are unaffected. If it cannot be created (e.g. the file
    system has no symlinks), fall back to the interpreter's absolute path: it works, but changing interpreters later needs init + `recruit --upgrade` again.
    """
    link = home / PY_LINK
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        tmp = link.with_name(f".python.{os.getpid()}")
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        tmp.symlink_to(python)
        os.replace(tmp, link)
        return str(link)
    except OSError as e:
        print(f"  ! cannot create the interpreter link {link} ({e}): installed scripts use {python} directly")
        return python


def linked_python(home: Path) -> str:
    """That link in the global dir; counts only if it resolves and can run the project; otherwise an empty string."""
    link = home / PY_LINK
    return str(link) if os.path.exists(link) and python_ok(str(link)) else ""


def namespace_ok() -> tuple:
    """Can the adapter be wrapped in a PID namespace (the "kill one pid" thing)? Returns (ok, note).

    The arguments match `namespace_prefix()` in `runtime/run.py` (`--map-user` keeping yourself first, falling back to
    `--map-root-user`): **change both together**. Failure is not fatal: the adapter starts directly, but interrupting a
    turn can only kill the process group, missing grandchildren in other sessions (e.g. commands from claude's Bash tool).
    """
    if not sys.platform.startswith("linux"):
        return False, ("this system has no PID namespaces (Linux only): adapters start directly; interrupting a turn "
                       "cleans up by process tree (ps ppid) as best it can, grandchildren adopted by launchd may be missed")
    exe = shutil.which("unshare")
    if not exe:
        return False, "no unshare (part of util-linux): install it so an adapter can be killed as a whole tree"
    tail = ["--pid", "--fork", "--mount-proc", "--kill-child"]
    for head in ([exe, f"--map-user={os.getuid()}", f"--map-group={os.getgid()}"],
                 [exe, "--map-root-user"]):
        try:
            if subprocess.run(head + tail + ["--", "/bin/true"],
                              capture_output=True, timeout=10).returncode == 0:
                return True, ", ".join(head[1:])
        except (OSError, subprocess.SubprocessError):
            continue
    return False, "the kernel refuses (unprivileged user namespaces off?): adapters start directly, kill only reaches the process group"


def deps() -> list:
    """Are the external dependencies there → [(state, name, note)].

    What each adapter needs is the `requires` in its manifest: adding an adapter only takes one line in that list,
    and both this and recruit check it. Missing ones are only reported (optional), never installed.
    """
    out = []
    exe = find_python()
    if exe:
        out.append((OK, "python >= 3.11", exe))
    else:
        out.append((MISSING, "python >= 3.11", "no new enough interpreter; the scripts use tomllib (needs 3.11+)"))
    for root, spec in adapter_specs():
        for cmd in spec.get("requires") or []:
            cmd = str(cmd)
            where = shutil.which(cmd)
            title = f"{cmd} (needed by the {root.name} adapter)"
            if where:
                out.append((OK, title, where))
            else:
                out.append((OPTIONAL, title, f"install it to use the {root.name} adapter"))
    ok, note = namespace_ok()
    out.append((OK if ok else OPTIONAL, "PID namespace (wraps the adapter so one kill clears everything)", note))
    return out


def wrapper(home: Path, python: str, script: Path) -> str:
    def escaped(value):
        return "".join(("\\" if c in '\\"$`' else "") + c for c in str(value))
    return BIN_WRAPPER.format(home=home, python=escaped(python), script=escaped(script))


def install_home_entries(home: Path, python: str) -> None:
    """Also place entries in the **global dir** (the same shim as those in `--bin`).

    Why: a manager in an instance needs to recruit, and all it has is the `.aaio/local/home` clue; whether PATH has
    entries, or `init --bin` was run, is unreliable. With these here, the identity file's
    `./<global dir>/recruit.py …` always runs. `python` is the interpreter link.
    """
    if not python:
        print("  ! no >= 3.11 interpreter found; entries in the global dir not placed (install python3.11, then run init again)")
        return
    for name, script in HOME_ENTRIES:
        path = home / name
        path.write_text(wrapper(home, python, script), encoding="utf-8")
        path.chmod(0o755)
    print(f"  · entries also placed in the global dir: {', '.join(name for name, _ in HOME_ENTRIES)}"
          f" (instances find it via `.aaio/local/home`, not PATH)")


HOME_MARK = ".aaio-install"    # same as uninstall.py; the content is bound to the actual install path


def preflight(home: Path, bin_dir: Path) -> None:
    """Check everything before writing entries, config or pointer. Accept only a dedicated dir or a recognizable old install."""
    if home in (Path.home().resolve(), Path(home.anchor)) or REPO.is_relative_to(home):
        sys.exit(f"use a dedicated global dir: {home}")
    if any(c.isspace() for c in str(home)):
        sys.exit("the global dir path cannot contain whitespace (installed scripts' shebangs do not support it)")
    if bin_dir.resolve() == home:
        sys.exit("--bin cannot be the same as the global dir")
    marker = home / HOME_MARK
    managed = [HOME_MARK, CONFIG_NAME, REGISTRY_NAME, SLOTS_DIR, "bin",
               *(name for _, name in install_sources()), *(name for name, _ in HOME_ENTRIES)]
    for name in managed:
        path = home / name
        if path.is_symlink() or (path.is_file() and path.stat().st_nlink != 1):
            sys.exit(f"refusing to overwrite a link: {path}")
    if marker.exists():
        if not marker.is_file() or marker.read_text() != str(home) + "\n":
            sys.exit(f"install marker does not match the dir: {home}")
    elif home.exists() and any(home.iterdir()):
        # Older installs have no marker; do not mistake an ordinary config dir for an old install.
        legacy = all((home / name).is_file() for name in
                     (CONFIG_NAME, REGISTRY_NAME, *MANAGER_FROM)) and (home / SLOTS_DIR).is_dir()
        if not legacy or "AAIO_HOME" not in (home / "watch.py").read_text(errors="replace"):
            sys.exit(f"the global dir is not empty and not an existing install: {home}; give an empty dir")
    link = home / PY_LINK
    if link.exists() and not link.is_symlink():
        sys.exit(f"refusing to overwrite an existing interpreter: {link}")
    for name, _ in BIN_ENTRIES:
        path = bin_dir / name
        if not path.exists() and not path.is_symlink():
            continue
        lines = []
        if not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1:
            with path.open(encoding="utf-8", errors="replace") as stream:
                lines = stream.read(4096).splitlines()
        if not (len(lines) >= 3 and lines[0] == "#!/bin/sh"
                and lines[1].startswith(ENTRY_MARKS)
                and (lines[2] == f"# AAIO home: {home}"
                     or lines[2].startswith(f'exec "{home / PY_LINK}" '))):
            sys.exit(f"entry name already taken: {path}; choose another --bin dir")


def install_bins(bin_dir: Path, python: str, home: Path) -> None:
    """Place entries in `bin_dir` so the project runs by name (with a >=3.11 interpreter; `python` is the interpreter link)."""
    if not python:
        print("  ! no >= 3.11 interpreter found; entries not placed (install python3.11, then run init again)")
        return
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, script in BIN_ENTRIES:
        path = bin_dir / name
        path.write_text(wrapper(home, python, script), encoding="utf-8")
        path.chmod(0o755)
    print(f"  · entries placed ({len(BIN_ENTRIES)}): {bin_dir}"
          f" ({', '.join(name for name, _ in BIN_ENTRIES)})")
    if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f"  ! {bin_dir} is not in PATH: entries work by name after `export PATH=\"{bin_dir}:$PATH\"`")


WRAPPER_TARGET = re.compile(r'^exec "(?:[^"\\]|\\.)*" "((?:[^"\\]|\\.)*)"', re.M)   # the script line of BIN_WRAPPER


def wrapper_target(path: Path):
    """The script an entry wrapper we wrote runs; None if it is not such a wrapper (or unreadable)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    found = WRAPPER_TARGET.search(text)
    return re.sub(r"\\(.)", r"\1", found.group(1)) if found else None


def entry_state(path: Path) -> tuple:
    """(state, note) of an entry: missing, or a wrapper whose script is gone (the repo moved / was restructured)."""
    if not path.exists():
        return MISSING, str(path)
    target = wrapper_target(path)
    if target and not Path(target).is_file():
        return MISSING, f"{path} runs {target}, which no longer exists (run this repo's `python3 instance/init.py`)"
    return OK, str(path)


def check(home: Path) -> list:
    """Whether the required things exist. Returns [(state, name, note)]."""
    wanted = [
        (home, "global dir"),
        (home / REGISTRY_NAME, "registry (tree root)"),
        (home / CONFIG_NAME, "config"),
    ] + [(home / name, f"script {name}") for _, name in install_sources()]
    out = []
    for path, title in wanted:
        if path.exists():
            out.append((OK, title, str(path)))
        else:
            out.append((MISSING, title, str(path)))
    for name, _ in HOME_ENTRIES:
        state, note = entry_state(home / name)
        out.append((state, f"entry {name} (instances use it to recruit)", note))
    out.append((OK if list((home / SLOTS_DIR).glob("*.lock")) else MISSING,
                f"lock pool ({SLOT_COUNT} concurrency locks)", str(home / SLOTS_DIR)))
    link = home / PY_LINK
    out.append((OK if linked_python(home) else MISSING, "interpreter link (all installed scripts point at it)",
                f"{link} → {os.path.realpath(link)}" if linked_python(home) else
                f"{link} missing or broken (run init once to create it / point it at a new interpreter)"))
    out += deps()
    return out


def report(home: Path) -> int:
    rows = check(home)
    marks = {OK: "✔", MISSING: "✘", OPTIONAL: "○"}
    for state, title, where in rows:
        print(f"  {marks.get(state, '?')} {title}\t{where}")
    missing = [title for state, title, _ in rows if state == MISSING]
    optional = [title for state, title, _ in rows if state == OPTIONAL]
    if missing:
        print(f"\n{len(missing)} missing: {', '.join(missing)}. Run `init.py` once to create them.")
        return 1
    print("\nAll present.")
    for title in optional:
        print(f"  optional, not installed: {title}")
    return 0


# ── command line ───────────────────────────────────────────────────────────

USAGE = "init.py [--home <dir>] [--bin <entry dir>] [--check]"

HELP = f"""usage: {USAGE}

Set up (or refresh) the global directory and the command entries. Safe to rerun after updating the repository:
config.toml, registry.toml, the lock pool and reserved.toml are created once and never overwritten.

options:
  --home <dir>      global directory (default: $AAIO_HOME, else ~/.aaio-home; if that is not writable, the first
                    writable of $XDG_DATA_HOME/aaio, <repo>/.aaio-home, ~/.cache/aaio-home, recorded in .aaio-home-path)
  --bin <dir>       where to put the six entries init.py, recruit.py, uninstall.py, watch.py, observer.py, serve.py
                    (default ~/.local/bin)
  --check           report installation and adapter CLIs without writing; pass --bin to check path conflicts too
  -h, --help        show this help

examples:
  python3 instance/init.py                     # install with the defaults
  init.py --check                              # what is there, what is missing
  init.py --home /tmp/trial/home --bin /tmp/trial/bin   # a throwaway install for trying things out
"""


def _die(msg: str) -> int:
    """One line of reason + one line of usage; exit 2."""
    print(msg, file=sys.stderr)
    print(f"usage: {USAGE}", file=sys.stderr)
    return 2


def parse_args(argv: list, value_opts=(), flag_opts=()):
    """Shared parsing (argv without the program name): returns (options, positional args).
    Accepts -h/--help (print USAGE, exit 0); unknown options / missing values / repeats all give one usage line and exit 2."""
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


def main(argv: list) -> int:
    opts, pos = parse_args(argv[1:], value_opts=("--home", "--bin"), flag_opts=("--check",))
    if pos:
        sys.exit(_die(f"extra arguments: {' '.join(pos)}"))
    explicit = None
    if "--home" in opts:
        explicit = Path(opts["--home"]).expanduser().resolve()
    elif os.environ.get(HOME_ENV):
        explicit = Path(os.environ[HOME_ENV]).expanduser().resolve()
    bin_dir = Path(opts["--bin"]).expanduser().resolve() if "--bin" in opts else DEFAULT_BIN
    if "--check" in opts:
        home = explicit or default_home()
        print(f"checking {home}:")
        if "--bin" in opts:
            try:
                preflight(home.resolve(), bin_dir)
            except (SystemExit, OSError) as exc:
                print(f"Installation blocked: {exc}. Stop and confirm paths before installing.", file=sys.stderr)
                return 1
        return report(home)

    if explicit is not None:                # given explicitly: error if not writable, do not quietly go elsewhere
        if not writable_dir(explicit):
            sys.exit(f"cannot create / write the global dir: {explicit}\n(you gave it explicitly; try a writable path)")
        home = explicit
    else:                                   # automatic choice: take the first usable candidate and record the pointer
        home = pick_home()
    home = home.resolve()
    preflight(home, bin_dir)
    home.chmod(0o700)
    print(f"global dir: {home}")

    # pick the interpreter: only one link in the global dir, the repo stays untouched; everything installed below points at it.
    found = find_python()
    if found:
        # The installed init entry itself runs via this link. Never replace it
        # with a symlink to itself; keep the original interpreter (possibly a venv).
        link = home / PY_LINK
        if Path(found).parent.resolve() / Path(found).name == link:
            found = str(link.readlink())
        python = install_python_link(home, found)
        print(f"  · interpreter: {home / PY_LINK} → {found}")
    else:
        python = ""
        print(f"  ! no >= {'.'.join(map(str, MIN_PYTHON))} interpreter found: installed scripts keep `env python3`"
              f" (install one and rerun, e.g. `uv python install 3.13`)")

    registry = home / REGISTRY_NAME
    if registry.exists():
        print(f"  · registry already present (left alone): {registry}")
    else:
        # the global table (tree root) is created **on**: works out of the box; to stop the whole tree use `scan off`, or stop watch.
        registry.write_text(
            "scan = true\n\n# Registry: top-level managers go here (recruit.py adds them).\n"
            "# The `scan` at the top is this group's switch (watch does not scan instances under a table that is off).\n",
            encoding="utf-8")
        print(f"  · registry: {registry}")

    config = home / CONFIG_NAME
    if config.exists():
        print(f"  · config already present (left alone): {config}")
    else:
        with config.open("x", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(config_template())
        print(f"  · config: {config}")

    config.chmod(0o600)

    for source, name in install_sources():
        if not source.is_file():
            sys.exit(f"cannot install: {source} is missing")
        dest = home / name
        shutil.copy2(source, dest)
        if python:
            rewrite_shebang(dest, python)     # so it can be run by hand even when the system python3 is too old
        print(f"  · installed: {name}")
    for name, mark in RETIRED.items():          # no longer installed: recruit and the observer use the repo's copy
        old = home / name
        if old.is_file() and not old.is_symlink() and mark in old.read_text(encoding="utf-8", errors="replace")[:400]:
            old.unlink()
            print(f"  · removed retired script: {name}")

    slots_dir = home / SLOTS_DIR
    slots_dir.mkdir(parents=True, exist_ok=True)
    if not list(slots_dir.glob("*.lock")):
        for i in range(SLOT_COUNT):
            (slots_dir / f"{i}.lock").touch()
        print(f"  · lock pool: {slots_dir} ({SLOT_COUNT} locks; add or delete the .lock files under it to change capacity)")
    else:
        print(f"  · lock pool already present ({len(list(slots_dir.glob('*.lock')))} locks, left alone): {slots_dir}")

    reserved = slots_dir / RESERVED_NAME
    if not reserved.exists():                 # create once only: its content is the user's own settings, never overwritten later
        reserved.write_text(RESERVED_TEMPLATE, encoding="utf-8")
        print(f"  · reserved locks: {reserved} (empty; write in it to keep a lock for someone)")

    install_home_entries(home, python)
    install_bins(bin_dir, python, home)
    marker = home / HOME_MARK
    if not marker.exists():
        marker.write_text(str(home) + "\n", encoding="utf-8")
    if explicit is None:
        write_pointer(home)

    ok, note = namespace_ok()
    print(f"  · PID namespace (interrupting a turn clears the whole tree through it): {'available' if ok else 'unavailable'}: {note}")
    needed = [(state, title) for state, title, _ in deps() if title.endswith(" adapter)")]
    found = [title.split(" ", 1)[0] for state, title in needed if state == OK]
    missing = [title for state, title in needed if state != OK]
    print(f"  · adapter CLIs found: {', '.join(found) or 'none'}")
    for title in missing:
        print(f"  ○ not installed: {title}")
    if not found:
        print("  ! no adapter CLI is installed yet: install one (pi is the default; see DEPLOY.md) before instances can run")

    print("\nNext: `recruit.py <path>` creates an instance (it only checks the global dir, never creates it).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
