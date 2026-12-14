#!/usr/bin/env python3
"""deliver.py <instance dir> — delivers outbox/: finds recipients through the registry tree, puts messages into their inbox/, moves originals to sent/.

**The header = the consecutive `key: value` lines at the start of the file** (at column 0, lowercase key, ASCII colon
followed by a space), up to the first line of any other shape — usually the blank line between header and body. Only
this block counts as the header: a `budget:` line etc. further down in the body does not count. Anything
malformed (uppercase, full-width colon, indentation, blank line before the header) simply is not that field; no guessing.

The recipient is written in a line `to: <name or path>` at the top (names are unique in the whole tree, so on seeing `from: X` just write `to: X`):

    name          looked up by name in the whole tree (a unique hit goes straight there; duplicates from hand-edited registries are refused)
    name/name/…   relative path: down from the nearest manager's table level by level (the middle parts must be managers)
    /name/…       absolute path: from the root (the table in the global directory)
    ..            up to the parent manager's table (so `../name` works too)
    .             the owner of my table (worker → its manager; manager → itself; kept for compatibility)

The budget travels with the message, **with no upper limit**: how many hops a chain can make is set by the
`budget` of the first message — filled in by the user when sending from the observer; this only takes one off per hop.
On delivery `budget: n` is written into the header; `budget: 0` = delivered but does not wake the recipient.
The budget is a persistent balance per instance: a new message raises it to the larger value, each message sent costs one
(minimum 0), and outgoing budget can be lowered on purpose. It is not recomputed per turn. Delivery retries are deduplicated
by the original message's identity, so nothing is charged twice.

**Messages ③ sends itself do not go in `outbox/` but in `local/system-outbox/`** (only backlog notices now): those
are charged by their own `budget` — a backlog notice needs `budget: 1` to wake the instance above, when this turn's budget is
most likely already 0. Everything else is the same (find the recipient, write `from:`, original into `sent/`).

**Live delivery**: while a turn runs, run.py looks at `outbox/` every few seconds and calls this script once when
something new was written; stdin then gives `{"min_age": seconds}` — files whose last change is younger than that are left
alone (may still be being written or edited) until next time. The final call gives none (= 0, deliver all).

**Scheduled delivery**: with `after: <minutes>` in the header, the file is delivered only once it was written (last
change) that many minutes ago; files not yet due stay in `outbox/` and do not count as undeliverable. When due they go like
any other message and are charged the same. ③ delivers the outbox first every time watch starts it (about every 60 s), so no
extra process is needed; this is also how an instance "wakes itself later" (recipient = itself). To see what is pending,
cancel or reschedule, look at / delete / edit the file in `outbox/`.

stdout is one JSON line: `{"report": null}` or `{"report": "<text for people>"}` — this script **does not write**
ERROR.md (that is step.py's job). Undeliverable originals stay in outbox/; each file is reported only once.

**Attachments**: one header line `attach: <path>` per attachment (the value is the whole line, paths may contain spaces;
relative paths are resolved against the sender's working directory `local/workdir`; absolute paths work too). On delivery the
attachments are **first** copied into the recipient's `inbox/files/<delivered message name without .md>/` (into a `.…tmp`
directory first, renamed once complete; `-2` added on name clashes), those lines are rewritten to **absolute paths** on the
recipient's side, and **then** the message is written — when the recipient sees the message, its attachments are complete.
Copy = a snapshot at the moment of delivery (for `after:` messages, copied when due). An attachment that is not a regular file,
cannot be read or exceeds 20 MB: the whole message is not delivered, stays in outbox and is reported once, like a wrong `to:`.
The original in `sent/` keeps the sender-side paths. The attachment directory name is derived from the original's mtime, so if
killed halfway, a retry only overwrites it with the same content.

**After a successful delivery that wakes the recipient (`budget > 0`), ask watch to scan at once**: send watch a
signal — it scans the whole tree (only tables whose switch is on), saving the wait for its next round (up to 60 s). When watch
is not running (= globally paused) nothing happens: the message stays in the recipient's `inbox/` until watch is back. At most once per run.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from budget_ledger import debit, receive_if_ready, reconcile

# ── Knobs ────────────────────────────────────────────────────────────

REGISTRY = "registry.toml"          # one table = the instances under one manager
WATCH_PID = "watch.pid"             # watch's pid in the global directory: asked to scan after delivering
WATCH_MARKER = "watch.py"           # to tell "is this pid still that watch"
WAKE_SIGNAL = signal.SIGUSR1        # signal that makes watch scan at once
POINTER_HOME = "local/home"         # points to the global directory
POINTER_MANAGER = "local/manager"   # points to "the node one level above me"
DEFAULT_BUDGET = 1                  # a message without budget counts as 1
MAX_DEPTH = 12                      # how many levels down the tree to go at most (guards against loops)
SYSTEM_OUTBOX = "local/system-outbox"   # what ③ sends itself (backlog notices): their own budget applies
AFTER_KEY = "after"                 # scheduled delivery: minutes after writing the file before it is delivered
AFTER_MAX_MINUTES = 7 * 24 * 60     # at most one week ahead; further is probably a mistake
ATTACH_KEY = "attach"               # attachments: one per header line
ATTACH_DIR = "inbox/files"          # where attachments go on the recipient side: a subdirectory of `inbox/`, not messages (`visible_files` only counts files)
ATTACH_MAX_BYTES = 20 * 1024 * 1024 # limit per attachment, same as `ops.py push`
POINTER_WORKDIR = "local/workdir"   # the sender's working directory: relative attachment paths resolve against it
INSTANCE_DIR = ".aaio"          # name of the instance directory in the deploy layout

REPORT_TITLE = "# Message not delivered"
REPORT_HINT = "To fix: correct the header of that file (all names are in the registry); it is delivered again automatically at the next wake."
NOT_INSTANCE = "@ names are not instances; messages cannot be delivered to them."   # recipient written as @… or a bare reserved word
RESERVED_SENDERS = ("user", "human", "system")          # senders outside the instances; no instance should have these names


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


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def poke(home: Path) -> bool:
    """After a delivery that wakes the recipient, ask watch to scan at once (same mechanism as the observer's poke).

    watch is the **only** waker: send it a signal and it scans the whole tree (only tables whose switch is on), and the
    recipient's message gets handled — saving the wait for watch's next round (up to 60 s).
    When watch is not running (= globally paused) nothing happens: the message stays in the recipient's `inbox/` until watch is back.
    This is a **helper**: it only looks at the pid and sends a signal; any error counts as "did not reach it".
    Setting `AAIO_TEST_NO_POKE` skips it entirely (for regression tests that step through timing by hand).
    """
    if os.environ.get("AAIO_TEST_NO_POKE"):
        return False
    try:
        pid = int((home / WATCH_PID).read_text(encoding="utf-8").strip())
        cmdline = proc_cmdline(pid)
    except (OSError, TypeError, ValueError):
        return False
    if WATCH_MARKER not in cmdline:
        return False
    try:
        os.kill(pid, WAKE_SIGNAL)
    except OSError:
        return False
    return True


def visible_files(d: Path) -> list:
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir()
                  if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp"))


def read_pointer(path: Path):
    try:
        return Path(path.read_text(encoding="utf-8").strip())
    except OSError:
        return None


def read_entries(table: Path) -> list:
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return [e for e in (data.get("instance") or []) if isinstance(e, dict) and e.get("path")]


def lookup_unique(table: Path, name: str):
    hits = [e for e in read_entries(table) if e.get("name") == name]
    if len(hits) > 1:
        return None, f"{table} has {len(hits)} instances named {name}; remove the duplicates in the registry first"
    return (hits[0], None) if hits else (None, None)


def find_in_tree(home: Path, name: str) -> list:
    """BFS from the tree root for every instance named `name`; returns `[(/absolute path, directory), ...]`."""
    matches, queue, seen = [], [(home / REGISTRY, "", 0)], set()
    while queue:
        table, prefix, depth = queue.pop(0)
        try:
            key = table.resolve()
        except OSError:
            key = table
        if depth > MAX_DEPTH or key in seen or not table.is_file():
            continue
        seen.add(key)
        for entry in read_entries(table):
            ename = str(entry.get("name") or "")
            target = Path(entry["path"])
            full = f"{prefix}/{ename}"
            if ename == name:
                matches.append((full, target))
            sub = target / REGISTRY
            if sub.is_file():
                queue.append((sub, full, depth + 1))
    return matches


def name_of(node: Path) -> str:
    """What a node (an instance's `.aaio`) is called in the table above it.

    In the deploy layout the instance directory is called `.aaio` and the directory name is not the name, so
    `node.name` cannot be used. If not found (e.g. a directory not created by recruit), use the name of the **deploy
    directory** (also `recruit`'s default); only if there is no `.aaio` level at all, use the directory name.
    """
    fallback = node.parent.name if node.name == ".aaio" and node.parent.name else node.name
    table = (read_pointer(node / POINTER_MANAGER) or node.parent) / REGISTRY
    for entry in read_entries(table):
        if Path(entry["path"]) == node:
            return str(entry.get("name") or fallback)
    return fallback


def my_name(inst: Path) -> str:
    """My name in the registry (written into `from:` on delivery)."""
    return name_of(inst)


# ── Tree: who I am, where the table is ───────────────────────────────

def owns_table(inst: Path) -> bool:
    """Am I a manager — the test is "my directory has a table of my workers" (only managers hold tables)."""
    return (inst / REGISTRY).is_file()


def base_table(inst: Path, home: Path) -> Path:
    """The nearest manager's table: mine if I have one, otherwise my manager's."""
    if owns_table(inst):
        return inst / REGISTRY
    return (read_pointer(inst / POINTER_MANAGER) or home) / REGISTRY


def up(table: Path, home: Path) -> Path:
    """One level up: the owner of this table, and the table of the node above it."""
    owner = table.parent
    if owner == home:
        return home / REGISTRY              # above the root is still the root
    return (read_pointer(owner / POINTER_MANAGER) or home) / REGISTRY


def dot_target(inst: Path, home: Path) -> Path:
    """`.` — the owner of my table."""
    if owns_table(inst):
        return inst
    return read_pointer(inst / POINTER_MANAGER) or home


def resolve(inst: Path, home: Path, to: str):
    """Name or path expression → `(recipient directory, None)` or `(None, why not)`."""
    to = to.strip()
    if not to:
        return None, "`to:` is empty"
    if to.startswith("@") or to in RESERVED_SENDERS:
        return None, NOT_INSTANCE       # people / the system etc. are not instances and cannot receive instance messages
    # Single bare name: search the whole tree, so `from: X` → `to: X` arrives; duplicates are refused.
    if "/" not in to and to not in (".", ".."):
        matches = find_in_tree(home, to)
        if len(matches) == 1:
            return matches[0][1], None
        if len(matches) > 1:
            paths = ", ".join(p for p, _ in matches)
            return None, f"the registry tree has several instances named {to} ({paths}); use a path or rename to remove the duplicates"
        return None, f"the registry tree has no instance named {to}"
    if to.startswith("/"):
        table, rest = home / REGISTRY, to[1:]
    else:
        segments = [s for s in to.split("/") if s]
        table = base_table(inst, home)
        while segments and segments[0] in (".", ".."):
            head = segments.pop(0)
            if head == ".":
                if segments:
                    return None, "`.` cannot be followed by a name"
                return dot_target(inst, home), None
            table = up(table, home)
        rest = "/".join(segments)
    parts = [p for p in rest.split("/") if p]
    if not parts:
        return None, f"`{to}` only reaches a table and names no recipient"
    target = None
    for i, part in enumerate(parts):
        entry, err = lookup_unique(table, part)
        if err:
            return None, err
        if entry is None:
            return None, f"{table} has no instance named {part}"
        target = Path(entry["path"])
        if i < len(parts) - 1:
            table = target / REGISTRY
            if not table.is_file():
                return None, f"{part} is not a manager (its directory has no {REGISTRY})"
    return target, None


# ── Header: to / budget / from ───────────────────────────────────────

HEAD_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*:(\s|$)")     # one header line: `key: value`


def head_size(lines: list) -> int:
    """Number of header lines: **the consecutive `key: value` lines at the start of the file**, up to the first line of another shape (usually the blank line).

    Only this block is the header. It used to be "search the first 10 lines", and a body starting with a
    `budget: 0` / `after: 30` / `to: xxx` line at column 0 was taken as header.
    """
    n = 0
    while n < len(lines) and HEAD_FIELD.match(lines[n]):
        n += 1
    return n


def head(text: str) -> str:
    lines = text.splitlines()
    return "\n".join(lines[:head_size(lines)])


def field(text: str, key: str):
    m = re.search(rf"^{key}:\s*(\S+)\s*$", head(text), re.M)
    return m.group(1) if m else None


def attach_values(text: str) -> list:
    """Values of all `attach:` lines in the header (whole line, trimmed; empty ones ignored)."""
    out = []
    for line in head(text).splitlines():
        m = re.match(rf"^{ATTACH_KEY}:(.*)$", line)
        if m and m.group(1).strip():
            out.append(m.group(1).strip())
    return out


def workdir_of(inst: Path) -> Path:
    """The instance's working directory (`local/workdir` pointer); if absent, guess from the layout: the parent of `.aaio`."""
    where = read_pointer(inst / POINTER_WORKDIR)
    if where is not None and str(where) not in ("", ".") and where.is_dir():
        return where
    return inst.parent if inst.name == INSTANCE_DIR else inst


def check_attachments(inst: Path, body: str) -> tuple:
    """→ (absolute paths of the attachments, problem or None). If any one fails, the whole message is not delivered."""
    paths = []
    for raw in attach_values(body):
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = workdir_of(inst) / path
        try:
            st = path.stat()
        except OSError:
            return [], f"attachment `{raw}` does not exist (relative paths resolve against the working directory {workdir_of(inst)})"
        if not path.is_file():
            return [], f"attachment `{raw}` is not a regular file (pack directories first)"
        if st.st_size > ATTACH_MAX_BYTES:
            return [], f"attachment `{raw}` is {st.st_size // (1024 * 1024)} MB, over the {ATTACH_MAX_BYTES // (1024 * 1024)} MB limit"
        if not os.access(path, os.R_OK):
            return [], f"attachment `{raw}` cannot be read"
        paths.append(path)
    return paths, None


def place_attachments(paths: list, target: Path, stem: str) -> list:
    """Copy attachments into the recipient's `inbox/files/<stem>/`: into a temporary directory first, renamed once complete. → recipient-side absolute paths."""
    if not paths:
        return []
    base = target / ATTACH_DIR
    base.mkdir(parents=True, exist_ok=True)
    final, tmp = base / stem, base / f".{stem}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    names = []
    for path in paths:
        name, n = path.name, 2
        while name in names:                            # same name: add -2, -3…
            name = f"{path.stem}-{n}{path.suffix}"
            n += 1
        names.append(name)
        shutil.copyfile(path, tmp / name)
    shutil.rmtree(final, ignore_errors=True)            # left by a delivery killed halfway last time: replace with this one
    os.replace(tmp, final)
    return [(final / name).resolve() for name in names]


def rewrite_attach(text: str, dests: list) -> str:
    """Replace the `attach:` lines in the header, in order, with the recipient-side paths."""
    lines = text.splitlines()
    tail = "\n" if text.endswith("\n") else ""
    queue = list(dests)
    for i in range(head_size(lines)):
        m = re.match(rf"^{ATTACH_KEY}:(.*)$", lines[i])
        if m and m.group(1).strip() and queue:
            lines[i] = f"{ATTACH_KEY}: {queue.pop(0)}"
    return "\n".join(lines) + tail


def set_budget(text: str, value: int) -> str:
    """Set the header's budget to value; if there is no such line, insert one after `to:`."""
    lines = text.splitlines()
    tail = "\n" if text.endswith("\n") else ""
    size = head_size(lines)
    for i, line in enumerate(lines[:size]):
        if re.match(r"^budget:\s*\S+\s*$", line):
            lines[i] = f"budget: {value}"
            return "\n".join(lines) + tail
    for i, line in enumerate(lines[:size]):
        if re.match(r"^to:\s*\S+\s*$", line):
            lines.insert(i + 1, f"budget: {value}")
            return "\n".join(lines) + tail
    return f"budget: {value}\n{text}"


def deliver(inst: Path, min_age: float = 0) -> str | None:
    """The target file name is derived from the original's mtime, so if killed after copying and before moving, a retry
    only overwrites with the same content and never delivers twice.

    `min_age` (seconds): files in `outbox/` whose last change is younger than this are left alone — not delivered, not reported, not counted.
    """
    home = read_pointer(inst / POINTER_HOME)
    if home is None:
        return f"{REPORT_TITLE}\n\nThe instance has no {POINTER_HOME}, so the registry tree cannot be found (create instances with recruit).\n"
    me = my_name(inst)
    reconcile(inst)
    reported_path = inst / "local" / "undeliverable.json"
    try:
        reported = json.loads(reported_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        reported = {}

    problems, still, poked = [], {}, False
    queue = ([(src, "outbox", False) for src in visible_files(inst / "outbox")]
             + [(src, SYSTEM_OUTBOX, True) for src in visible_files(inst / SYSTEM_OUTBOX)])
    for src, box, trusted in queue:
        if not trusted and min_age and time.time() - src.stat().st_mtime < min_age:
            continue                                    # just written: may be unfinished; next time
        key = f"{box}/{src.name}@{src.stat().st_mtime_ns}" if trusted else f"{src.name}@{src.stat().st_mtime_ns}"
        body = src.read_text(encoding="utf-8", errors="replace")
        to = field(body, "to")
        if not to:
            target, why = None, "no `to:` line at the top"
        else:
            target, why = resolve(inst, home, to)
        if target is None or not (target / "IDENTITY.md").is_file():
            still[key] = True
            if key not in reported:
                problems.append(f"- {box}/{src.name}: {why or f'{to} does not look like an instance directory'}; "
                                f"not delivered, the original is still in {box}/.")
            continue
        wait = field(body, AFTER_KEY)
        if wait is not None:                            # scheduled delivery: stays in outbox until due
            if not wait.isdigit() or not 0 < int(wait) <= AFTER_MAX_MINUTES:
                still[key] = True
                if key not in reported:
                    problems.append(f"- outbox/{src.name}: `{AFTER_KEY}: {wait}` is invalid, it must be whole minutes"
                                    f" (1–{AFTER_MAX_MINUTES}); not delivered, the original is still in outbox/.")
                continue
            if time.time() < src.stat().st_mtime + int(wait) * 60:
                continue
        attachments, trouble = check_attachments(inst, body)
        if trouble:                                     # attachment problem: the whole message is not delivered, reported once like a wrong to:
            still[key] = True
            if key not in reported:
                problems.append(f"- {box}/{src.name}: {trouble}; not delivered, the original is still in {box}/.")
            continue
        # File names use **local time**: same as the old system's records and the runtime's backlog report (`run.py`); not UTC
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(src.stat().st_mtime))
        name = f"{stamp}-{me}-{src.name}"
        if (inst / "sent" / name).exists():  # original name reused within the same second: do not mistake another letter for a redelivery
            name = f"{stamp}-{src.stat().st_mtime_ns % 10**9:09d}-{me}-{src.name}"
        if not re.search(r"^from:", head(body), re.M):
            body = f"from: {me}\n{body}"
        wanted = field(body, "budget")
        if trusted:  # driver backlog alerts keep their own budget.
            budget_out = int(wanted) if wanted is not None and wanted.isdecimal() else DEFAULT_BUDGET
        else:
            budget_out = debit(inst, key)
            if wanted is not None and wanted.isdecimal():
                budget_out = min(int(wanted), budget_out)
        body = set_budget(body, budget_out)
        (target / "inbox").mkdir(exist_ok=True)
        if attachments:                                 # attachments first, then the message
            body = rewrite_attach(body, place_attachments(attachments, target, Path(name).stem))
        if not any((target / "inbox" / d / name).is_file() for d in ("read", "done")):
            write_atomic(target / "inbox" / name, body)
        receive_if_ready(target, name, budget_out)
        os.replace(src, inst / "sent" / name)
        if budget_out > 0 and not poked:                    # ask watch to scan after delivering
            poked = True
            poke(home)

    if still != reported:
        write_atomic(reported_path, json.dumps(still, ensure_ascii=False))
    if not problems:
        return None
    return REPORT_TITLE + "\n\n" + "\n".join(problems) + "\n\n" + REPORT_HINT + "\n"


USAGE = "deliver.py <instance dir>    (stdin may give {\"min_age\": seconds})"


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    if len(argv) != 1 or argv[0].startswith("-"):
        print(f"usage: {USAGE}", file=sys.stderr)
        return 2
    try:
        opts = {} if sys.stdin is None or sys.stdin.isatty() else json.loads(sys.stdin.read() or "{}")
    except ValueError:
        opts = {}
    min_age = opts.get("min_age") if isinstance(opts, dict) else None
    min_age = min_age if isinstance(min_age, (int, float)) and not isinstance(min_age, bool) else 0
    print(json.dumps({"report": deliver(Path(argv[0]).resolve(), max(0, min_age))}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
