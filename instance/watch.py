#!/usr/bin/env python3
"""watch.py [<root registry.toml>] [--interval seconds] — waking: one process scans the whole tree.

One table = the instances under one manager: the root one lives in the global directory, and each manager's own
directory has one listing its workers. watch starts from the **root table** and recursively discovers every table in the
tree — **one process for the whole tree** (replacing the two layers of watch, "global + per group").

Each round does two things:

  · **discover**: walk down from the root table recursively through every readable table (also through tables that are off);
  · **scan**: only for tables with `scan = true` at the top, call each of their instances once — start its
    `runtime/run.py` (without waiting; whether there is work is up to the instance and its log).

`scan` is a **group switch**, default `false` (not scanned). A manager turns its own group on and off:
`ops.py scan on|off` (or the switch in the observer). Instances in a group that is off are **never started**.

It does not look at instance states nor wait for them; it waits quietly, and anyone can make it scan at once (`--wake`) —
deliverers (the observer's send, `deliver.py`) use this to skip "waiting for the next round". When watch is not running,
nobody can wake anything and all wakes have no effect (this is the "global pause").

    watch.py [<root>]               run in the foreground (a round every 60 s by default)
    watch.py [<root>] --interval 5  change the interval
    watch.py [<root>] --daemon      go to the background (run this to keep it resident; there is no autostart, start it yourself)
    watch.py [<root>] --status      running or not + the tables and switches of the whole tree
    watch.py [<root>] --stop        stop (= global pause: no new turns start; **turns already running finish**)
    watch.py [<root>] --stop-all    stop, and **also interrupt the turns running** anywhere in the tree (= `ops.py stop` for each)
    watch.py [<root>] --wake        make it scan at once
    watch.py -h / --help            show this help

Without `<root>` it uses `registry.toml` in the **global directory** (`AAIO_HOME`, otherwise `~/.aaio-home`);
only if that is missing too is it an error.

`--stop` vs `--stop-all`: watch detaches the instances it starts (each in its own session), so stopping only watch lets
running turns run to their end. `--stop-all` "calls a halt": it stops watch first (so nobody gets woken again), then runs
each running instance's own `ops.py stop` — that turn is killed and its batch gets `budget` 0, so **after watch is started
again it does not restart by itself** (assign it again to continue). Not needed just to shut down: shut down directly, and
after the reboot the killed turn continues in its original conversation.

**The pipe**: while watch runs it keeps a `watch.fifo` in the global directory. Instances are in PID namespaces
and their scripts can neither see nor kill outside processes, so `ops.py stop <worker>` inside an instance writes "please
stop it" into this pipe, and watch runs that instance's `ops.py stop` outside on its behalf (only for instances registered
in the tree), leaving a receipt in the instance's `local/stop.reply`. The roster also tells whether watch runs by "is anyone
listening on this pipe". Pipes can only be created on Linux file systems; if it cannot be created, a line goes to the log and everything else works as usual.

**One watch per root table** (the exclusive `watch.lock` blocks a second one); the pid and log live **in the root table's
directory** (= the global directory).
"""
import sys
if sys.version_info < (3, 11):   # run straight from the repository with a too-old system python3: say so plainly
    sys.exit("Python 3.11+ is required (tomllib): use the entry installed by init (e.g. `watch.py`), or `python3.11+ <this script>`.")
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

# ── Knobs ────────────────────────────────────────────────────────────

DEFAULT_INTERVAL = 60           # seconds between rounds
DRIVER = Path("runtime") / "run.py"     # ③'s entry (in each instance's runtime/; which ④ depends on the instance's adapter/)
REGISTRY = "registry.toml"      # one table = the instances under one manager (needed to discover the whole tree)
HOME_ENV = "AAIO_HOME"      # overrides the global directory: takes precedence over the pointer below
HOME_POINTER = Path(__file__).resolve().parent.parent / ".aaio-home-path"
                                # repository root: one line = the global directory chosen by init (only written when chosen automatically)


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


DEFAULT_HOME = default_home()   # where to look for registry.toml without `<root>`
MAX_DEPTH = 12                  # how many levels down the tree to go at most (guards against loops)
PID_NAME = "watch.pid"
LOCK_NAME = "watch.lock"        # single-instance lock: only one watch per root table (see run)
LOG_NAME = "watch.log"
MARKER = "watch.py"             # to tell "is this pid still our watch"
STOP_WAIT = 5.0                 # longest wait in seconds for it to exit on stop
WAKE_SIGNAL = signal.SIGUSR1    # makes it scan at once
FIFO_NAME = "watch.fifo"        # scripts inside instances pass requests through this pipe: in PID namespaces, signals cannot get out
FIFO_STOP = "stop"              # one request per line: `stop<TAB>instance dir<TAB>receipt id` — please interrupt this instance's running turn
STOP_REPLY = Path("local") / "stop.reply"   # receipt written into the instance when done (the requester waits for it)
TOKEN_CHARS = frozenset("0123456789abcdef")
FIFO_FAIL_TEXT = "cannot create the pipe ({path}: {why}): instances cannot see that watch is running, and `ops.py stop` cannot stop others"
FIFO_STRANGER_TEXT = "someone asked to stop a directory that is not in the tree; ignored: {inst}"
FIFO_STOP_TEXT = "on request from an instance, interrupted: {inst} — {result}"

START_TEXT = "watch started: {table}, a round every {interval:g} s, scanning the whole tree"
RUNNING_TEXT = "running (pid {pid}): {table}"
ALREADY_TEXT = "already running (pid {pid}): {table} (--stop first to restart)"
NOT_RUNNING_TEXT = "not running: {table}"
STOPPED_TEXT = "stopped: pid {pid}"
STUBBORN_TEXT = "pid {pid} ignored SIGTERM and is still alive"
WOKE_TEXT = "woken: pid {pid} ({table})"
OPS = "ops.py"                  # the instance's operations script (deployed with it by recruit): `--stop-all` calls it for each
OPS_TIMEOUT = 60                # seconds to wait for one instance's `ops.py stop`
IN_NAMESPACE_ENV = "AAIO_IN_NAMESPACE"  # marker ③ sets for processes in the namespace (see `runtime/run.py`)
STOP_ALL_NONE_TEXT = "No instance in the tree is running."
STOP_ALL_DONE_TEXT = "Interrupted {n} running instances: {names}"
STOP_ALL_FAIL_TEXT = "  ! not stopped: {name} ({path}) — {why}"
STOP_ALL_HINT_TEXT = "(The interrupted batches have budget 0: they will not restart by themselves after watch is started again.)"
SKIP_TEXT = "  skipped (no {driver}): {inst}"
READ_FAIL_TEXT = "cannot read table (skipped): {table} — {why}"
NOT_FOUND_TEXT = ("root table does not exist: {table}\n"
                  "(without `<root>` the global directory's {reg} is used; run `init.py` to create the global directory first, or give a root table explicitly)")
OPEN_MARK = "[on]"
SHUT_MARK = "[off]"
BAD_TABLE_MARK = "[!]"
NO_DIR_TEXT = "{name}: the entry's directory is gone ({path})"
BAD_MANAGER_TEXT = "{name}: declared a manager in the table, but its directory has no {registry} ({path})"

WAKE = threading.Event()        # has anyone asked us to scan at once


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_table(table: Path) -> tuple:
    """Read a table: returns (entries, this group's switch, why unreadable). The switch defaults to off."""
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except OSError as e:
        return [], False, f"cannot open ({e})"
    except tomllib.TOMLDecodeError as e:
        return [], False, f"broken TOML ({e})"
    entries = [e for e in (data.get("instance") or []) if isinstance(e, dict) and e.get("path")]
    return entries, data.get("scan") is True, None


def discover(root: Path) -> list:
    """Recursively from the root table through every readable table (also through tables that are off).

    Returns a list of `{table, entries, scan, why}` (non-empty `why` = this table is unreadable; entries/switch not trustworthy).
    """
    out, seen, queue = [], set(), [(root, 0)]
    while queue:
        table, depth = queue.pop(0)
        if depth > MAX_DEPTH or table in seen or not table.is_file():
            continue
        seen.add(table)
        entries, scan, why = load_table(table)
        out.append({"table": table, "entries": entries, "scan": scan, "why": why})
        if why:
            continue
        for entry in entries:
            sub = Path(entry["path"]) / REGISTRY
            if sub.is_file():
                queue.append((sub, depth + 1))
    return out


def entry_problems(entry: dict) -> list:
    """Does this entry match the facts on disk (warnings for people)."""
    path = Path(entry["path"])
    name = str(entry.get("name") or path.name)
    if not path.is_dir():
        return [NO_DIR_TEXT.format(name=name, path=path)]
    if entry.get("role") == "manager" and not (path / REGISTRY).is_file():
        return [BAD_MANAGER_TEXT.format(name=name, registry=REGISTRY, path=path)]
    return []


def alive(pid) -> bool:
    if not pid:
        return False
    try:
        cmdline = proc_cmdline(pid)
    except (OSError, TypeError, ValueError):
        return False
    return MARKER in cmdline


def read_pid(root: Path):
    try:
        return int((root.parent / PID_NAME).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def scan_once(root: Path, children: list) -> None:
    """Walk the whole tree once and call each instance of the tables that are on."""
    for row in discover(root):
        if row["why"]:
            print(READ_FAIL_TEXT.format(table=row["table"], why=row["why"]), flush=True)
            continue
        if not row["scan"]:
            continue
        for entry in row["entries"]:
            inst = Path(entry["path"])
            driver = inst / DRIVER
            if not driver.is_file():
                print(SKIP_TEXT.format(driver=DRIVER, inst=inst), flush=True)
                continue
            (inst / "local").mkdir(parents=True, exist_ok=True)
            err = open(inst / "local" / "run.err", "ab")
            children.append(subprocess.Popen(
                [sys.executable, str(driver), str(inst)],
                stdin=subprocess.DEVNULL, stdout=err, stderr=err, start_new_session=True))
            err.close()


def tree_report(root: Path) -> tuple:
    """The whole tree for people: one line per table (on/off, how many instances), plus mismatch warnings."""
    lines, warnings = [], []
    for row in discover(root):
        if row["why"]:
            lines.append(f"{BAD_TABLE_MARK} {row['table']}  unreadable: {row['why']}")
            continue
        mark = OPEN_MARK if row["scan"] else SHUT_MARK
        lines.append(f"{mark} {row['table']}  {len(row['entries'])} instances")
        for entry in row["entries"]:
            warnings += entry_problems(entry)
    return lines, warnings


def status(root: Path) -> int:
    pid = read_pid(root)
    running = alive(pid)
    print(RUNNING_TEXT.format(pid=pid, table=root) if running else NOT_RUNNING_TEXT.format(table=root))
    lines, warnings = tree_report(root)
    print("Whole tree:")
    for line in lines:
        print("  " + line)
    if warnings:
        print("Mismatches:")
        for problem in warnings:
            print("  ! " + problem)
    return 0 if running else 1


def stop(root: Path) -> int:
    pid = read_pid(root)
    if not alive(pid):
        (root.parent / PID_NAME).unlink(missing_ok=True)
        print(NOT_RUNNING_TEXT.format(table=root))
        return 1
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + STOP_WAIT
    while time.time() < deadline:
        if not alive(pid):
            (root.parent / PID_NAME).unlink(missing_ok=True)
            print(STOPPED_TEXT.format(pid=pid))
            return 0
        time.sleep(0.1)
    print(STUBBORN_TEXT.format(pid=pid))
    return 1


def running_pids(inst: Path) -> list:
    """Does this instance have running processes now: pids in `local/*.pid` alive with command lines still naming this instance.

    Same test as `ops.py`'s `is_ours` (③'s `run.pid` and ④'s `adapter.pid` are both here).
    """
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


def stop_all(root: Path) -> int:
    """Stop watch first, then interrupt every running turn in the tree one by one (each instance's own `ops.py stop`).

    Ignores the `scan` switches: a running instance in a group that is off (switched off after it started) is stopped too.
    Exit code: 1 if any could not be stopped.
    """
    pid = read_pid(root)
    if alive(pid):
        if stop(root) != 0:                 # watch did not even stop: go no further, or it would wake the ones just stopped
            return 1
    else:
        (root.parent / PID_NAME).unlink(missing_ok=True)
        print(NOT_RUNNING_TEXT.format(table=root))
    stopped, failed, seen = [], [], set()
    for row in discover(root):
        for entry in row["entries"]:
            inst = Path(entry["path"])
            if inst in seen or not running_pids(inst):
                continue
            seen.add(inst)
            name = str(entry.get("name") or inst.name)
            ops = inst / OPS
            if not ops.is_file():
                failed.append((name, inst, f"the instance has no {OPS}"))
                continue
            try:
                proc = subprocess.run([sys.executable, str(ops), "stop", "--json"],
                                      capture_output=True, text=True, timeout=OPS_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired) as e:
                failed.append((name, inst, str(e)))
                continue
            if proc.returncode != 0 or running_pids(inst):
                failed.append((name, inst, (proc.stderr or "process still there").strip()[-200:]))
            else:
                stopped.append(name)
    if stopped:
        print(STOP_ALL_DONE_TEXT.format(n=len(stopped), names=", ".join(stopped)))
        print(STOP_ALL_HINT_TEXT)
    elif not failed:
        print(STOP_ALL_NONE_TEXT)
    for name, inst, why in failed:
        print(STOP_ALL_FAIL_TEXT.format(name=name, path=inst, why=why))
    return 1 if failed else 0


def wake(root: Path) -> int:
    """Make it scan at once. If it is not running nothing happens (all wakes have no effect)."""
    pid = read_pid(root)
    if not alive(pid):
        print(NOT_RUNNING_TEXT.format(table=root))
        return 1
    os.kill(pid, WAKE_SIGNAL)
    print(WOKE_TEXT.format(pid=pid, table=root))
    return 0


# ── The pipe: scripts inside instances ask us to act ──────────

def tree_instances(root: Path) -> set:
    """Instance directories registered anywhere in the tree (switches ignored)."""
    return {Path(entry["path"]) for row in discover(root) for entry in row["entries"]}


def open_fifo(home: Path):
    """Create and open the pipe, returning the fd; if it cannot be created (e.g. the global directory is on a Windows
    drive) print a line and return None.

    Opened **read-write**: we count as a writer ourselves, so the reading end gets no EOF when others write and close,
    and no reopening is needed; the outside test "is anyone listening" (does a non-blocking write-open give ENXIO) only
    looks at whether there is a reader, which becomes "nobody" as soon as we exit — no cleanup needed.
    """
    path = home / FIFO_NAME
    try:
        if path.exists() and not stat.S_ISFIFO(path.stat().st_mode):
            path.unlink()
        if not path.exists():
            os.mkfifo(path, 0o600)
        return os.open(path, os.O_RDWR)
    except OSError as e:
        print(FIFO_FAIL_TEXT.format(path=path, why=e), flush=True)
        return None


def handle_request(root: Path, line: str) -> None:
    """Handle one line from the pipe. Only `stop` is accepted, and only for instances **registered in the tree** (anyone can write to the pipe)."""
    parts = line.split("\t")
    if len(parts) != 3 or parts[0] != FIFO_STOP:
        return
    inst, token = Path(parts[1]), parts[2]
    if not token or len(token) > 64 or not set(token) <= TOKEN_CHARS:
        return
    if inst not in tree_instances(root):
        print(FIFO_STRANGER_TEXT.format(inst=inst), flush=True)
        return
    ops = inst / OPS
    try:
        # We are outside the namespace: this `ops.py stop` can see and kill the instance's processes (like `--stop-all`).
        # Drop the "I am in a namespace" marker from the environment so it does not pass the request back to us.
        env = {k: v for k, v in os.environ.items() if k != IN_NAMESPACE_ENV}
        proc = subprocess.run([sys.executable, str(ops), "stop", "--json"],
                              capture_output=True, text=True, timeout=OPS_TIMEOUT, env=env)
        result = json.loads(proc.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
        result = {"ok": False, "error": str(e) or type(e).__name__}
    if not isinstance(result, dict):
        result = {"ok": False, "error": "ops.py did not answer with a table"}
    print(FIFO_STOP_TEXT.format(inst=inst, result=json.dumps(result, ensure_ascii=False)), flush=True)
    try:
        write_atomic(inst / STOP_REPLY, json.dumps(dict(result, token=token), ensure_ascii=False) + "\n")
    except OSError:
        pass


def listen(root: Path, fd: int) -> None:
    """Guard the pipe and handle each line as it comes (in its own thread; normally blocked on read, no CPU)."""
    buf = b""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            return
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            try:
                handle_request(root, raw.decode("utf-8", "replace").strip())
            except Exception as e:              # one failed request must not take the listener down
                print(f"a request from the pipe failed: {e}", flush=True)


def daemonize(log_path: Path) -> None:
    """Go to the background: double fork + new session, stdin/stdout/stderr connected to the log file."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(fd, 1)
    os.dup2(fd, 2)


def run(root: Path, interval: float) -> None:
    # Single instance: an exclusive lock blocks a second one (two watches on one root table would both scan, and their pid files would overwrite each other).
    # The lock follows the process and is released when it exits; no cleanup needed.
    lock = open(root.parent / LOCK_NAME, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(ALREADY_TEXT.format(pid=read_pid(root), table=root), flush=True)
        return
    write_atomic(root.parent / PID_NAME, f"{os.getpid()}\n")
    children = []
    print(START_TEXT.format(table=root, interval=interval), flush=True)
    fifo = open_fifo(root.parent)
    if fifo is not None:
        threading.Thread(target=listen, args=(root, fifo), daemon=True).start()
    while True:
        children = [c for c in children if c.poll() is None]     # do not wait, just reap
        scan_once(root, children)
        WAKE.wait(interval)             # wait quietly; scan again at once when woken by `--wake`
        WAKE.clear()


# ── Command line ─────────────────────────────────────────────────────

USAGE = "watch.py [<root>] [--interval <seconds>] [--daemon | --status | --stop | --stop-all | --wake]"

HELP = f"""usage: {USAGE}

The waker: one process walks the whole registry tree and starts a turn for every instance that has work (new
messages, a retry that is due). Instances only run while watch is running. One watch per global directory.

  (no flag)         run in the foreground (Ctrl+C stops it)
  --daemon          run in the background; its log is <global dir>/watch.log
  --status          is it running, and the tree it sees (which groups are on / off, how many instances)
  --stop            stop waking anyone; turns already running finish normally
  --stop-all        stop waking and also interrupt the turns that are running
  --wake            scan now instead of waiting for the next round
  --interval <s>    seconds between rounds (default 60; a new message also triggers a scan)
  <root>            the root registry.toml (default: <global dir>/registry.toml)
  -h, --help        show this help

A group's instances are only woken while its table is on: managers use `./.aaio/ops.py scan on|off`, the user
can also click the switch on the manager's row in the observer.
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


def root_table(pos: list) -> Path:
    """The root table: as given (expanded, made absolute), otherwise `registry.toml` in the global directory."""
    return Path(pos[0]).expanduser().resolve() if pos else DEFAULT_HOME / REGISTRY


def main(argv: list) -> int:
    opts, pos = parse_args(argv[1:], value_opts=("--interval",),
                           flag_opts=("--daemon", "--status", "--stop", "--stop-all", "--wake"))
    if len(pos) > 1:
        sys.exit(_die(f"too many arguments: {' '.join(pos[1:])}"))
    modes = [f for f in ("--daemon", "--status", "--stop", "--stop-all", "--wake") if f in opts]
    if len(modes) > 1:
        sys.exit(_die(f"only one of these may be given: {', '.join(modes)}"))
    if "--interval" in opts and any(f in opts for f in ("--status", "--stop", "--stop-all", "--wake")):
        sys.exit(_die("--interval only applies when running watch; it cannot go with --status / --stop / --stop-all / --wake"))
    table = root_table(pos)
    if not table.is_file():                 # not found is an error; do not silently scan nothing
        sys.exit(_die(NOT_FOUND_TEXT.format(table=table, reg=REGISTRY)))
    interval = DEFAULT_INTERVAL
    if "--interval" in opts:
        try:
            interval = float(opts["--interval"])
        except ValueError:
            sys.exit(_die(f"--interval needs a number of seconds: {opts['--interval']}"))
    if "--status" in opts:
        return status(table)
    if "--stop" in opts:
        return stop(table)
    if "--stop-all" in opts:
        return stop_all(table)
    if "--wake" in opts:
        return wake(table)
    pid = read_pid(table)
    if alive(pid):                          # a watch is already running: do not start a second one (the lock in run is the backstop)
        print(ALREADY_TEXT.format(pid=pid, table=table))
        return 1
    if "--daemon" in opts:
        daemonize(table.parent / LOG_NAME)
    signal.signal(WAKE_SIGNAL, lambda *_: WAKE.set())
    run(table, interval)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        sys.exit(0)
