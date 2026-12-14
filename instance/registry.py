#!/usr/bin/env python3
"""registry.py <registry.toml> <list|scan|add|remove> … — reads and writes registries, nothing else.

One registry = the instances under one manager: the root one lives in the global directory and lists top-level
managers; each manager's own directory has one listing its workers.

At the top of a table is a **group switch** `scan = true|false` (default `false`): watch only scans tables that are
on; instances in a group that is off are **never started**. A manager turns its own group on with `scan on`.

    registry.py <table> list [--json]                     # human-readable; --json for machines
    registry.py <table> scan on|off                       # turn waking for this group on/off
    registry.py <table> add <name> <path> [description] [--role <manager|worker|chatbot>]
    registry.py <table> remove <name>

All four commands only work on **a table already on disk** (a missing table is an error, exit 1; it is not created for you).
add / remove / scan print one JSON line to stdout (for scripts such as recruit to parse), with or without `--json`; only
`list` has both a human-readable (default) and a JSON (`--json`) output. Concurrent writes wrap "read—modify—write" in
flock, and writes go to a temporary file + rename. It does no access control.
"""
import sys
if sys.version_info < (3, 11):   # run straight from the repository with a too-old system python3: say so plainly
    sys.exit("Python 3.11+ is required (tomllib): use the entry installed by init (e.g. `registry.py`), or `python3.11+ <this script>`.")
import fcntl
import json
import os
import sys
import tomllib
from pathlib import Path

REGISTRY = "registry.toml"          # to tell "is this entry a manager" (does its own directory have a table)
FIELDS = ("name", "path", "role", "description")
ROLES = ("manager", "worker", "chatbot")
MAX_DEPTH = 12
RESERVED_NAMES = frozenset((".", "..", "user", "human", "system"))
HEADER = """# Registry: the instances under this manager.
# `scan` at the top is this group's switch (watch only scans tables with scan = true).
# One [[instance]] each: name / path / role / description.
"""

USAGE = ("registry.py <table> list [--json] | registry.py <table> scan on|off | "
         "registry.py <table> add <name> <path> [description] [--role <manager|worker|chatbot>] | "
         "registry.py <table> remove <name>")


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load(path: Path) -> tuple:
    """Read a table: returns (switch, entries). Unreadable content counts as an empty table; broken TOML exits on the spot
    (otherwise writing back would wipe out other people's entries)."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return False, []
    except tomllib.TOMLDecodeError as e:
        sys.exit(f"cannot read the registry ({path}): {e}")
    entries = [e for e in (data.get("instance") or []) if isinstance(e, dict)]
    return data.get("scan") is True, entries


def dump(scan: bool, entries: list) -> str:
    """The switch first (top-level TOML keys must come before the first [[instance]]), then the header comment, then the entries."""
    out = [f"scan = {'true' if scan else 'false'}\n\n", HEADER]
    for e in entries:
        out.append("[[instance]]\n")
        for field in FIELDS:
            out.append(f"{field} = {json.dumps(e.get(field, ''), ensure_ascii=False)}\n")
        out.append("\n")
    return "".join(out)


def validate_name(name: str) -> str | None:
    """Instance names are unique in the whole tree and used directly in `to:` / `from:`; they must not clash with addressing / reserved syntax."""
    if not name or any(c.isspace() for c in name):
        return "instance names must not be empty or contain whitespace"
    if "/" in name:
        return f"instance names must not contain `/`: {name}"
    if name.startswith("@") or name in RESERVED_NAMES:
        return f"instance names must not be reserved or start with `@`: {name}"
    return None


def tree_home(table: Path) -> Path | None:
    """Locate the global directory from a registry's location (read the `local/home` pointer if present; if the table itself is in the global directory, use its parent)."""
    resolved = table.resolve()
    pointer = resolved.parent / "local" / "home"
    if pointer.is_file():
        try:
            home = Path(pointer.read_text(encoding="utf-8").strip()).resolve()
            if (home / REGISTRY).is_file():
                return home
        except OSError:
            pass
    if resolved.name == REGISTRY and (resolved.parent / REGISTRY).is_file():
        return resolved.parent
    return None


def find_conflicts_in_tree(home: Path, name: str) -> list:
    """Scan the whole registry tree; returns the paths of tables that already have an entry with this name."""
    hits, queue, seen = [], [(home / REGISTRY, 0)], set()
    while queue:
        table, depth = queue.pop(0)
        try:
            key = table.resolve()
        except OSError:
            key = table
        if depth > MAX_DEPTH or key in seen or not table.is_file():
            continue
        seen.add(key)
        _, entries = load(table)
        if any(e.get("name") == name for e in entries):
            hits.append(table)
        for e in entries:
            p = e.get("path")
            if p:
                sub = Path(p) / REGISTRY
                if sub.is_file():
                    queue.append((sub, depth + 1))
    return hits


def update(path: Path, change) -> tuple:
    """flock around "read—modify—write": two instances changing it at once never wipe each other out.
    `change(switch, entries)` returns the new `(switch, entries)`."""
    lock = open(path.with_name(path.name + ".lock"), "a+")
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        scan, entries = change(*load(path))
        write_atomic(path, dump(scan, entries))
    return scan, entries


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
            print(f"usage: {USAGE}\n\nInternal: the single writer of registry.toml files, called by recruit.py (add / remove) and the\n"
                  "observer (scan). Use `recruit.py` to add or remove instances and `./.aaio/ops.py scan on|off` (managers) or the\n"
                  "observer to switch waking for a group.")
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
    opts, pos = parse_args(argv[1:], value_opts=("--role",), flag_opts=("--json",))
    if len(pos) < 2:
        sys.exit(_die("a table and a command are required"))
    path, command = Path(pos[0]), pos[1]
    rest = pos[2:]

    if command not in ("list", "scan", "add", "remove"):
        sys.exit(_die(f"unknown command: {command}"))
    if not path.is_file():                 # all four commands only work on a table already on disk; it is not created for you
        sys.exit(f"table does not exist: {path}")

    if command == "list":
        if rest:
            sys.exit(_die(f"list takes no arguments: {' '.join(rest)}"))
        scan, entries = load(path)
        if "--json" in opts:
            print(json.dumps({"scan": scan, "entries": entries}, ensure_ascii=False))
        else:
            print(f"scan = {'true' if scan else 'false'}")
            for e in entries:
                print(f"{e.get('name', '')}\t{e.get('path', '')}\t"
                      f"{e.get('role', '')}\t{e.get('description', '')}")
        return 0

    if command == "scan":
        if len(rest) != 1 or rest[0] not in ("on", "off"):
            sys.exit(_die("scan needs on or off"))
        want = rest[0] == "on"
        scan, entries = update(path, lambda _s, es: (want, es))
        print(json.dumps({"ok": True, "scan": scan, "entries": len(entries)}, ensure_ascii=False))
        return 0

    if command == "add":
        if not 2 <= len(rest) <= 3:
            sys.exit(_die("add needs <name> <path> [description]"))
        name, target = rest[0], str(Path(rest[1]).resolve())
        if bad := validate_name(name):
            sys.exit(bad)
        description = rest[2] if len(rest) == 3 else ""
        role = str(opts.get("--role") or "").strip()
        if not role:                      # if not given, judge by what is on disk (has its own table = manager)
            role = "manager" if (Path(target) / REGISTRY).is_file() else "worker"
        if role not in ROLES:
            sys.exit(_die(f"--role must be one of {' / '.join(ROLES)}"))

        def change(scan, entries):
            if any(e.get("name") == name for e in entries):
                sys.exit(f"the registry already has an instance named {name} ({path})")
            return scan, entries + [{"name": name, "path": target, "role": role,
                                     "description": description}]

        home = tree_home(path)
        if home is not None:
            tree_lock = open(home / "registry.tree.lock", "a+")
            with tree_lock:
                fcntl.flock(tree_lock, fcntl.LOCK_EX)
                conflicts = find_conflicts_in_tree(home, name)
                if conflicts:
                    sys.exit(f"the registry tree already has an instance named {name} ({conflicts[0]})")
                scan, entries = update(path, change)
        else:
            scan, entries = update(path, change)
        print(json.dumps({"ok": True, "name": name, "role": role, "entries": len(entries)},
                         ensure_ascii=False))
        return 0

    if command == "remove":
        if len(rest) != 1:
            sys.exit(_die("remove needs <name>"))
        name = rest[0]

        def change(scan, entries):
            left = [e for e in entries if e.get("name") != name]
            if len(left) == len(entries):
                sys.exit(f"the registry has no instance named {name} ({path})")
            return scan, left

        scan, entries = update(path, change)
        print(json.dumps({"ok": True, "name": name, "entries": len(entries)}, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
