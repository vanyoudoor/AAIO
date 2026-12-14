#!/usr/bin/env python3
"""get_lock.py <instance path> — hands out concurrency locks (one per adapter call).

The lock pool lives in `<global dir>/slots/`: `0.lock`, `1.lock`, … — **the number of empty files is the number of slots**;
to change capacity, add or remove files (no config change). Who holds one is decided by **file locks** (`flock`): `run.py`
keeps it, and when the process exits or crashes the kernel releases it.

Rules (`used` = locks taken in total, `mine` = locks taken by this group, `N` = number of locks):

    used < N-1                 give (to anyone)
    used == N-1 and mine == 0  give (this group holds no lock yet: a "new group" gets the last one)
    used == N-1 and mine > 0   refuse (a group already holding locks may not take the last one)
    used == N                  refuse

**So with a single group, at most N-1 can run at once** (the last lock is always kept for "a group not yet in"); to let
that group use all N, add one more lock file.

`used` and `mine` come from this script's books in `<global dir>/locks.state` (one line per "this lock was given to which
**group** and which **instance**"). A record whose holder is gone (`flock` succeeds = nobody holds it) is erased and **written
back** — handing out, no slot and `--snapshot` all reconcile once; this is how crashes return locks automatically.
**Locks handed out less than 1 second ago are not probed**: at that moment the holder is about to take it, and probing would misjudge it as free.

To keep a lock for someone (a reserved lock): write it into `<global dir>/slots/reserved.toml` (`init` creates an empty one
with instructions and **never overwrites it afterwards**) — the key is the lock file name, the value must **say group or instance**:

    "6.lock" = "group:librarians"        # shared by this group
    "5.lock" = "instance:main-researcher"   # only for this one instance

(Group and instance names may coincide, so the prefix is required; without one it counts as **a mistake** — ignored, so the
lock is not locked forever, and `--snapshot` reports it.) Others cannot get such a lock and it is not among their candidates;
the named group / instance gets it first when it asks.

    get_lock.py <instance path>       # give one: stdout is one JSON line {"ok":true,"lock":"…","group":"…"}
    get_lock.py --snapshot [global dir]   # for people: who holds each lock now (reconciles first, shows only the facts)
    get_lock.py --snapshot --json [global dir]   # same, for scripts

**To know "is this instance really running a turn", ask here** (`--snapshot --json`, does it hold a lock) — do not
read `/proc` or probe others' locks yourself. Instances run in PID namespaces and cannot see outside processes, while file
locks ignore namespaces. Probing happens only here also because probing (lock and release) can itself block someone about to
take the lock: here it shares one serial lock with handing out, and **locks on the books are never probed again** (see `survey`).
"""
import sys
if sys.version_info < (3, 11):   # run straight from the repository with a too-old system python3: say so plainly
    sys.exit("Python 3.11+ is required (tomllib): use the entry installed by init (e.g. `get_lock.py`), or `python3.11+ <this script>`.")
import fcntl
import json
import os
import sys
import time
import tomllib
from pathlib import Path

# ── Configuration ────────────────────────────────────────────────────

# Reserved locks are written in the global directory's `slots/reserved.toml` (not in this script: init overwrites this
# script with the repository's copy every time): `"lock file name" = "group:name"` or `"instance:name"` — only for it.
RESERVED_NAME = "reserved.toml"     # relative to the lock pool directory

GROUP_PREFIX = "group:"
INSTANCE_PREFIX = "instance:"

# ── Knobs ────────────────────────────────────────────────────────────

SLOTS_DIR = "slots"                 # lock files live here (relative to the global directory)
STATE_NAME = "locks.state"          # the books: one line per "this lock was given to whom"
GATE_NAME = "locks.gate"            # for serializing (only one hand-out at a time)
GRACE = 1.0                         # how long after handing out a lock it is not probed
REGISTRY_NAME = "registry.toml"     # present = this node is a manager (the group name is what its parent table calls it)
POINTER_MANAGER = "local/manager"   # points to "the node one level above me"
POINTER_HOME = "local/home"         # points to the global directory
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


# ── Which group this instance belongs to (same rule as the old slots.py / roster.py) ──

def read_pointer(path: Path):
    try:
        return Path(path.read_text(encoding="utf-8").strip())
    except OSError:
        return None


def table_name_of(path: Path) -> str:
    """What a node is called in its parent table (falls back to the directory name)."""
    table = (read_pointer(path / POINTER_MANAGER) or path.parent) / REGISTRY_NAME
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return path.name
    for entry in data.get("instance") or []:
        if isinstance(entry, dict) and entry.get("path") and Path(entry["path"]).resolve() == path.resolve():
            return entry.get("name") or path.name
    return path.name


def group_of(inst: Path) -> str:
    """Which group this instance belongs to: up along `local/manager`, the name of **the nearest manager with a table**.

    A top-level manager is a group of its own; without a pointer (e.g. a directory not created by recruit) use the instance
    directory name, so it forms a group of its own and never distorts others' shares.
    """
    inst = Path(inst).resolve()
    seen = set()
    node = inst
    while node not in seen:
        seen.add(node)
        if (node / REGISTRY_NAME).is_file():
            return table_name_of(node)
        parent = read_pointer(node / POINTER_MANAGER)
        if parent is None or not parent.is_dir():
            break
        node = parent.resolve()           # the pointer may hold a path with unresolved symlinks
    return inst.name


def reserved_for(spec):
    """Parse a value from the reserved-lock file into `("group", name)` / `("instance", name)`; None if malformed."""
    if not spec:
        return None
    kind, _, name = str(spec).partition(":")
    name = name.strip()
    if not name:
        return None
    if kind == GROUP_PREFIX.rstrip(":"):
        return ("group", name)
    if kind == INSTANCE_PREFIX.rstrip(":"):
        return ("instance", name)
    return None


def global_home(inst: Path) -> Path:
    home = read_pointer(Path(inst) / POINTER_HOME)
    if home is None or not home.is_dir():
        sys.exit(f"the instance has no usable {POINTER_HOME} pointer (create instances with recruit)")
    return home


# ── Lock pool + books ────────────────────────────────────────────────

class Locks:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.dir = self.home / SLOTS_DIR
        self.state_path = self.home / STATE_NAME
        self.gate_path = self.home / GATE_NAME
        self.reserved_path = self.dir / RESERVED_NAME
        self.reserved_error = ""              # why the reserved-lock file could not be read (reported by `--snapshot`)

    def reserved(self) -> dict:
        """Reserved locks: `{lock file name: the written value}`. No file = none; unreadable also counts as none (do not lock locks forever)."""
        self.reserved_error = ""
        try:
            data = tomllib.loads(self.reserved_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            self.reserved_error = str(e)
            return {}
        return {str(k): v for k, v in data.items() if not isinstance(v, dict)}

    def slots(self) -> list:
        """Lock files (sorted by name). The number of empty files is the number of slots."""
        try:
            return sorted(self.dir.glob("*.lock"))
        except OSError:
            return []

    def _read_state(self) -> dict:
        """{lock file name: (group, time handed out, instance path)} (old books lack the third item; read as empty string)"""
        out = {}
        try:
            text = self.state_path.read_text(encoding="utf-8")
        except OSError:
            return out
        for line in text.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            try:
                out[parts[0]] = (parts[1], float(parts[2]), parts[3] if len(parts) > 3 else "")
            except ValueError:
                continue
        return out

    def _write_state(self, state: dict) -> None:
        tmp = self.state_path.with_name("." + self.state_path.name + ".tmp")
        tmp.write_text("".join(f"{k}\t{v[0]}\t{v[1]:.3f}\t{v[2] if len(v) > 2 else ''}\n"
                               for k, v in sorted(state.items())), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _occupied(self, path: Path) -> bool:
        """Probe this lock: True if someone holds it (released right after probing)."""
        try:
            f = open(path, "a+")
        except OSError:
            return False
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True                       # could not take it = someone holds it
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            return False
        finally:
            f.close()

    def reconcile(self) -> dict:
        """Reconcile once: erase records whose holder is gone, **writing back if anything changed**. Returns the reconciled books.

        The caller must hold the gate (the same serial lock as handing out), or it would overwrite someone handing out.
        """
        state = self._read_state()
        before = set(state)
        self._held(state, time.time())
        if set(state) != before:
            self._write_state(state)
        return state

    def _held(self, state: dict, now: float) -> dict:
        """`{lock file name: group}` still held on the books; records whose holder is gone are erased along the way (only in the copy passed in).

        Locks handed out less than GRACE seconds ago are not probed: at that moment the holder has not taken it yet and
        probing would misjudge it as free. **Exception**: the "who holds it" line in the lock file was already written by this
        instance after this hand-out (`taken_after_grant`) — the holder did take it and is not "about to"; probing blocks
        nobody, and if nobody holds it, the turn has finished and returned it.
        """
        for name, entry in list(state.items()):
            at = entry[1]
            path = self.dir / name
            if not path.is_file():
                state.pop(name, None)          # the lock file itself is gone
            elif ((now - at >= GRACE or taken_after_grant(path, entry))
                  and not self._occupied(path)):
                state.pop(name, None)          # nobody holds it = returned (normal exit or crash)
        return {k: v[0] for k, v in state.items()}

    def foreign(self, slots: list, state: dict) -> set:
        """Locks not on the books but held with `flock` by someone (taken without being handed out).

        Nobody is "about to take" a lock that is not on the books, so probing it blocks nobody (`survey` does the same). If
        they were not excluded, a lock actually held would be handed out: the holder cannot take it and asks again, each ask
        adds a fresh record that counts as "held" within GRACE — eating up all slots at once.
        """
        return {p.name for p in slots if p.name not in state and self._occupied(p)}

    def grant(self, inst: Path, group: str) -> tuple:
        """Compute used / mine and pick a lock. Gives `(lock file, note)`; refusal gives `(None, reason)`."""
        now = time.time()
        ids = {("group", group), ("instance", table_name_of(Path(inst)))}
        state = self.reconcile()              # write back expired records even with no slot; do not leave them for the next hand-out
        held = self._held(state, now)
        slots = self.slots()
        foreign = self.foreign(slots, state)
        used, mine = len(held) + len(foreign), sum(1 for g in held.values() if g == group)
        reserved = self.reserved()
        total = len(slots)
        if not total:
            return None, f"{self.dir} has no locks at all (run init.py once to create them)"

        def reserved_to(name: str):
            """Who this lock is kept for: `("group"|"instance", name)`; None if not reserved or malformed (= anyone may use it)."""
            return reserved_for(reserved.get(name))

        def for_me(name: str) -> bool:
            who = reserved_to(name)
            return who is None or who in ids

        cand = [p for p in slots if for_me(p.name)]
        if not cand:
            return None, "no lock is available to you (all are reserved for others)"
        cand.sort(key=lambda p: (0 if reserved_to(p.name) in ids else 1, p.name))
        free = [p for p in cand if p.name not in held and p.name not in foreign]
        if not free:
            return None, f"no slot: all {total} locks are held (your group holds {mine})"
        if used < total - 1 or (used == total - 1 and mine == 0):
            pick = free[0]
            state[pick.name] = (group, now, str(inst))
            self._write_state(state)
            return pick, f"gave {pick.name}"
        return None, (f"no slot: {total} in total, {used} held; "
                      f"the last one is only for groups holding no lock, and your group holds {mine}")


def taken_after_grant(path: Path, entry: tuple) -> bool:
    """Was the "who holds it" line in the lock file written **after this hand-out** by the instance on the books.

    After taking a lock the holder writes `group\tinstance name\tinstance path\tpid\ttime`; if the time is fractional (newer ③
    writes milliseconds) and not earlier than the hand-out, the lock just handed out has been taken. Older ③ wrote whole
    seconds, almost always earlier than the hand-out — then fall back to the original "no probing within GRACE".
    """
    note = holder_note(path)
    if len(note) < 5 or len(entry) < 3 or not entry[2] or note[2] != entry[2]:
        return False
    try:
        return float(note[4]) >= entry[1]
    except ValueError:
        return False


def holder_note(path: Path) -> list:
    """The line the holder writes into the lock file after taking it: `[group, instance name, instance path, pid, time]` (empty list if unreadable)."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return []
    return text.split("\t") if text else []


def survey(home: Path) -> list:
    """What each lock really looks like now: `[{lock, held, group, instance, path, since}, …]` (reconciles once first).

    **The gate is held throughout** (the same serial lock as handing out), and **locks on the books are not probed again**:
    what remains on the books after reconciling is either really held, or handed out less than GRACE seconds ago with the
    holder about to take it — probing then (lock and release) would block it. Only locks not on the books are probed (held without a hand-out).
    """
    locks = Locks(home)
    slots = locks.slots()
    if not slots:
        return []
    out = []
    with open(locks.gate_path, "a+") as gate:
        fcntl.flock(gate.fileno(), fcntl.LOCK_EX)
        state = locks.reconcile()
        for path in slots:
            who = state.get(path.name)
            held = True if who else locks._occupied(path)
            note = holder_note(path) if held else []
            inst = (who[2] if who and len(who) > 2 else "") or (note[2] if len(note) > 2 else "")
            out.append({"lock": path.name, "held": held,
                        "group": (who[0] if who else (note[0] if note else "")) if held else "",
                        "instance": (table_name_of(Path(inst)) if inst else "") if held else "",
                        "path": inst if held else "",
                        "since": who[1] if who else None})
    return out


def snapshot(home: Path, as_json: bool = False) -> int:
    """For people: who holds each lock now. **Reconciles first**, so it only shows the facts — free means free."""
    locks = Locks(home)
    rows = survey(home)
    if as_json:
        print(json.dumps({"ok": True, "slots": rows}, ensure_ascii=False))
        return 0
    print(f"Lock pool {locks.dir} ({len(rows)} locks)")
    now = time.time()
    for row in rows:
        if not row["held"]:
            print(f"  · {row['lock']}\tfree")
            continue
        holder = f"group {row['group']}" if row["group"] else "(holder not written)"
        if row["instance"]:
            holder += f" · instance {row['instance']}"
        print(f"  · {row['lock']}\theld\t{holder}\t{(now - row['since']) / 60:.1f} min"
              if row["since"] else f"  · {row['lock']}\theld\t{holder}")
    reserved = locks.reserved()
    if locks.reserved_error:
        print(f"  reserved: {locks.reserved_path} **cannot be read** (treated as no reserved locks): {locks.reserved_error}")
    for name, spec in sorted(reserved.items()):
        who = reserved_for(spec)
        if who is None:
            print(f"  reserved: {name} → **malformed** (write `group:name` or `instance:name`): {spec!r}")
        elif not (locks.dir / name).is_file():
            print(f"  reserved: {name} → **no such lock** (no such file in the pool)")
        else:
            print(f"  reserved: {name} → only for {'group' if who[0] == 'group' else 'instance'} \"{who[1]}\"")
    return 0


# ── Command line ─────────────────────────────────────────────────────

USAGE = "get_lock.py <instance path> | get_lock.py --snapshot [--json] [global dir]"

HELP = f"""usage: {USAGE}

The machine-wide concurrency locks (<global dir>/slots/*.lock): at most that many turns run at the same time, and
one group can take all but the last free lock. Turns take and return locks by themselves; you only need --snapshot.

  --snapshot [dir]  show who holds which lock now (default: this install's global directory)
  --json            with --snapshot: machine-readable
  <instance path>   (used by the runtime) ask for a lock for this instance: prints the lock to hold, or refuses
  -h, --help        show this help

Add or delete .lock files under slots/ to change the capacity; slots/reserved.toml keeps a lock for one group or instance.
"""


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


def main(argv: list) -> int:
    opts, pos = parse_args(argv[1:], flag_opts=("--snapshot", "--json"))
    if "--snapshot" in opts:
        if len(pos) > 1:
            sys.exit(_die(f"too many arguments: {' '.join(pos[1:])}"))
        return snapshot(Path(pos[0]).expanduser().resolve() if pos else DEFAULT_HOME, "--json" in opts)
    if "--json" in opts:
        sys.exit(_die("--json only goes with --snapshot"))
    if len(pos) != 1:
        sys.exit(_die("an instance path is required" if not pos else f"too many arguments: {' '.join(pos[1:])}"))
    inst = Path(pos[0]).expanduser().resolve()
    home = global_home(inst)
    locks = Locks(home)

    # Serialize: only one hand-out at a time (the gate is a separate file whose inode never changes)
    with open(locks.gate_path, "a+") as gate:
        fcntl.flock(gate.fileno(), fcntl.LOCK_EX)
        group = group_of(inst)
        pick, why = locks.grant(inst, group)

    if pick is None:
        print(why, file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "lock": str(pick), "group": group,
                      "instance": table_name_of(inst)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
