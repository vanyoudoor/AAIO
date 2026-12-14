#!/usr/bin/env python3
"""roster.py — list the members of this group, and how they are doing.

    ./.aaio/roster.py             # for people
    ./.aaio/roster.py --json      # for machines

"This group" = the nearest registry table + its owner: **one manager line (marked `◆`)**, then its workers (workers and
sub-managers). Whoever runs it gets the same: a worker sees its manager and peers, a manager sees itself and its workers.
The output has two parts, **facts only, as short as possible** — models run this often; what each word means and
what to do when something is off are in the identity file and not repeated here:

  1. **Group members** (useful to anyone): one line each — name, role, state (since when), unread `inbox` count (and how many
     of those are `budget: 0` and will not wake it, if any), roughly how large the current conversation's context is (same
     method as the observer: the latest real reading + a character estimate for what came after, all estimated if there is
     no reading; a conversation to be replaced at the next wake — past TTL / `fresh` — shows 0).
  2. **For the manager** (labelled at the start of the line; workers can ignore it): one line with three items — whether
     watch is running, this group's `scan`, and the `scan` of the table above (which decides whether this manager itself gets woken).

    ◆ boss (manager, you) idle 3 h · inbox 0 · context 26k
    · w1 (worker) running 12 min · last activity 40 s ago · inbox 3 (1 will not wake) · context 123k
    for manager: watch running · group scan on · upper scan on

**Read-only**: wakes nobody, changes nothing. The member list follows the registry; states are read from each
instance's `local/status.json` (written by the driver every tick) and `STALLED.md` (only present when stalled) — so it can run
any time without anyone awake. One exception: when the file says "running" but the process is gone (shutdown, killed), it
shows "interrupted" — otherwise after a reboot the roster would say it is running forever.

**"Running or not" does not look at processes**: this script is mostly run by models inside instances, and instances
are in PID namespaces that see no outside processes (nothing in `/proc`, signals cannot reach). So whether an instance is
running a turn is asked from `get_lock.py` in the global directory (does it hold a concurrency lock); whether watch is
running is told by whether anyone listens on its pipe.
"""
import base64
import errno
import gzip
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent      # my own `.aaio/`
TABLE = "registry.toml"
HOME_POINTER = Path("local") / "home"
MANAGER_POINTER = Path("local") / "manager"
STATUS_NAME = Path("local") / "status.json"
STALLED_NAME = "STALLED.md"
INBOX_NAME = "inbox"
RUN_PID = Path("local") / "run.pid"         # ③'s pid: when locks cannot be asked, fall back to checking whether "says running" really runs
WATCH_PID = "watch.pid"                     # watch's pid in the global directory
WATCH_MARKER = "watch.py"                   # to tell "is this pid still that watch"
WATCH_FIFO = "watch.fifo"                   # the pipe watch listens on in the global directory: someone listening = watch is running
LOCK_SCRIPT = "get_lock.py"                 # the lock script in the global directory: only it is asked who holds locks
LOCK_TIMEOUT = 20                           # seconds to wait for its answer
SESSION_POINTER = Path("local") / "session"  # id of the current conversation
DB = Path("local") / "events.db"          # the log (written by ③; only read here)
HEAD_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*:(\s|$)")   # one header line: `key: value` (same rule as the driver)
CHARS_PER_TOKEN = 3                         # token estimate: characters per token (same as the constant in the observer's observer_data)
IDENTITY_NAME = "IDENTITY.md"               # the system prompt part: identity file + tool descriptions (included in estimates, as in the observer)
TOOLS_DIR = Path("adapter") / "tools"
FILE_READ_MAX = 64 * 1024                   # at most this many bytes read per file for these two (same as the observer)
RUNTIME_RUN = Path("runtime") / "run.py"        # the instance's ③: how long an idle conversation lives is whatever it says
TTL_LINE = re.compile(r"^SESSION_TTL_MINUTES\s*=\s*(\d+)", re.M)
DEFAULT_TTL_MINUTES = 50                    # default if unreadable (same as SESSION_TTL_MINUTES in runtime/run.py)
FRESH = Path("local") / "fresh"             # left by `ops.py fresh`: the next wake starts a new conversation
RUNNING_STATES = ("request",)               # values in status.json meaning "this turn is running" (written by ③ before calling the adapter)
HEAD_MARK = "◆"                             # marks the group head (manager) line
MEMBER_MARK = "·"
AGE_UNITS = ((86400, "d"), (3600, "h"), (60, "min"))
STATE_TEXT = {                              # words only; what each means is in the identity file
    "idle": "idle",
    "request": "running",
    "busy": "queued",
    "ok": "done",
    "error": "error",
    "backoff": "backing off",
    "stalled": "stalled",
    "stopped": "stopped",
    "interrupted": "interrupted",
    "hold": "on hold",
    "crashed": "crashed",
    "unknown": "never run",
}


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


def read_pointer(path: Path):
    try:
        return Path(path.read_text(encoding="utf-8").strip())
    except OSError:
        return None


def visible(path: Path) -> list:
    """Items in `inbox` not yet moved: hidden files and half-written `.tmp` do not count (same rule as the driver)."""
    if not path.is_dir():
        return []
    return sorted(p for p in path.iterdir()
                  if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp"))


def read_entries(table: Path) -> list:
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return [e for e in (data.get("instance") or []) if isinstance(e, dict) and e.get("path")]


def my_table() -> Path:
    """The nearest table: mine if I have one (manager), otherwise my manager's."""
    if (HERE / TABLE).is_file():
        return HERE / TABLE
    upper = read_pointer(HERE / MANAGER_POINTER) or read_pointer(HERE / HOME_POINTER)
    return (upper or HERE.parent) / TABLE


def group_head(table: Path) -> Path:
    """Where this group's head (manager) is: me if the table is in my own directory, otherwise the node above me."""
    if table == HERE / TABLE:
        return HERE
    return read_pointer(HERE / MANAGER_POINTER) or HERE


INSTANCE_DIR = ".aaio"                  # the instance directory always has this name under the deploy directory: it is not a name


def fallback_name(inst: Path) -> str:
    """What to use when the name is not in the table: the name of the **deploy directory** (also what `recruit` uses without `--name`).

    Instance directories are always called `.aaio`; using that as the name would make everyone `.aaio`.
    """
    return inst.parent.name if inst.name == INSTANCE_DIR and inst.parent.name else inst.name


def name_of(inst: Path) -> str:
    """What an instance is called in the table above it (falls back to the deploy directory's name — same test as `deliver.py`'s `my_name`)."""
    table = (read_pointer(inst / MANAGER_POINTER) or inst.parent) / TABLE
    for entry in read_entries(table):
        if Path(str(entry["path"])) == inst:
            return str(entry.get("name") or fallback_name(inst))
    return fallback_name(inst)


def span(seconds) -> str:
    """How long something has lasted: `3 h`, `12 min`; under a minute is `<1 min`."""
    if not isinstance(seconds, (int, float)):
        return ""
    for limit, unit in AGE_UNITS:
        if seconds >= limit:
            return f"{int(seconds // limit)} {unit}"
    return "<1 min"


def last_activity(inst: Path):
    """Latest moment of activity in this turn: the last event of the current conversation, `response.part` (streaming),
    `local/subagent.beat` (a black-box adapter's subagent at work), the newest file in `outbox/` — whichever is latest.
    Black-box adapters emit events as they run, so the last event's time is "when the latest request got a result". None if nothing."""
    times = []
    for path in [inst / "response.part", inst / "local" / "subagent.beat", *visible(inst / "outbox")]:
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            pass
    try:
        sid = (inst / SESSION_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        sid = ""
    db = inst / DB
    if sid and db.is_file():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                row = conn.execute("SELECT MAX(ts) FROM events WHERE session_id=?", (sid,)).fetchone()
            finally:
                conn.close()
            if row and isinstance(row[0], (int, float)):
                times.append(row[0])
        except sqlite3.Error:
            pass
    return max(times) if times else None


def ago(seconds) -> str:
    if not isinstance(seconds, (int, float)):
        return ""
    for limit, unit in AGE_UNITS:
        if seconds >= limit:
            return f"{int(seconds // limit)} {unit} ago"
    return "just now"


def cmdline_of(pid) -> str:
    try:
        return proc_cmdline(pid)
    except (OSError, TypeError, ValueError):
        return ""


_HOLDERS = {}                               # cache: {global directory: set of instance paths holding locks | None} (asked once per run)


def slot_holders(home):
    """Instances holding a concurrency lock right now (set of paths): ask `get_lock.py --snapshot --json` in the global directory.

    None if it cannot be asked (no global directory, no script, an answer we do not recognize) — the caller falls back.
    """
    key = str(home)
    if key not in _HOLDERS:
        _HOLDERS[key] = None
        script = Path(home) / LOCK_SCRIPT if home else None
        if script is not None and script.is_file():
            try:
                proc = subprocess.run([sys.executable, str(script), "--snapshot", "--json", str(home)],
                                      capture_output=True, text=True, timeout=LOCK_TIMEOUT)
                data = json.loads(proc.stdout.strip().splitlines()[-1])
                if proc.returncode == 0 and data.get("ok") is True:
                    _HOLDERS[key] = {str(row["path"]) for row in data["slots"]
                                     if row.get("held") and row.get("path")}
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError,
                    TypeError, AttributeError):
                pass
    return _HOLDERS[key]


def really_running(inst: Path) -> bool:
    """Is this instance really running a turn: does it hold a concurrency lock (one turn = holding a lock to call the adapter).

    If locks cannot be asked (broken global directory; ③ then also starts directly without limits or locks), fall back to the
    old way: the `local/run.pid` pid is alive and its command line names this instance — only accurate outside namespaces, but better than always "interrupted".
    """
    holders = slot_holders(read_pointer(inst / HOME_POINTER))
    if holders is not None:
        return str(inst) in holders
    try:
        pid = int((inst / RUN_PID).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return str(inst) in cmdline_of(pid)


def fifo_listened(path: Path):
    """Is anyone listening on this pipe: True / False; None if there is no such pipe at all.

    Opened non-blocking for "write": with no reader the kernel answers ENXIO at once. It only opens and closes, writes nothing —
    the listening end (watch keeps it open read-write) receives nothing.
    """
    try:
        if not stat.S_ISFIFO(os.stat(path).st_mode):
            return None
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as e:
        return False if e.errno == errno.ENXIO else None
    os.close(fd)
    return True


def watch_of(home) -> dict:
    """Is watch running: is anyone listening on its pipe in the global directory.

    Only without this pipe (watch started by an old version, or the pipe could not be created) fall back to `watch.pid` + the
    command line check — which is only accurate outside namespaces.
    """
    try:
        pid = int((Path(home) / WATCH_PID).read_text(encoding="utf-8").strip())
    except (OSError, TypeError, ValueError):
        pid = None
    listened = fifo_listened(Path(home) / WATCH_FIFO)
    running = listened if listened is not None else (pid is not None and WATCH_MARKER in cmdline_of(pid))
    return {"running": running, "pid": pid if running else None}


def scan_of(table: Path):
    """The `scan` switch at the top of this table (off by default); None if the table cannot be read."""
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return data.get("scan") is True


def silent_count(files: list) -> int:
    """How many of these messages are `budget: 0` — delivered but **will not wake** it (notes, or stopped tasks)."""
    n = 0
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        size = 0                                # header = the consecutive `key: value` lines at the start
        while size < len(lines) and HEAD_FIELD.match(lines[size]):
            size += 1
        head = "\n".join(lines[:size])
        if re.search(r"^budget:\s*0\s*$", head, re.M):
            n += 1
    return n


def model_chars(type_: str, payload: dict) -> int:
    """Characters one event puts into the model **after projection** — the same algorithm per event as the observer's
    `observer_data.model_chars` (`error` / `user_note` do not go to the model; thinking blocks count their decoded text)."""
    total = 0
    if type_ == "user_message":
        total += len(str(payload.get("text") or ""))
    elif type_ == "assistant_message":
        for part in payload.get("blocks") or []:
            kind = part.get("kind")
            if kind == "text":
                total += len(str(part.get("text") or ""))
            elif kind == "thinking":
                try:
                    total += len(base64.b64decode(part.get("opaque_b64", "")).decode("utf-8", "replace"))
                except (ValueError, TypeError):
                    pass
            elif kind == "tool_use":
                total += len(json.dumps(part.get("input"), ensure_ascii=False))
    elif type_ == "tool_result":
        total += len(str(payload.get("inline") or ""))
    return total


def read_limited(path: Path) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(FILE_READ_MAX).decode("utf-8", "replace")
    except OSError:
        return ""


def anchor_tokens(payload: dict):
    """The real `prompt_tokens` (positive integer) this reply carries; None if absent."""
    usage = payload.get("usage")
    value = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def context_tokens(inst: Path):
    """Roughly how large the current conversation's context is (tokens) — **same method as the observer's `/context` `estimate_tokens`**:

    - the log has replies with a real `prompt_tokens` (the input of that request, recorded when the adapter stored it):
      take the latest one, plus a character estimate for the events after it (`CHARS_PER_TOKEN` characters per token);
    - none at all (that adapter does not report it, or has not yet): system prompt (identity file + tool descriptions) plus the whole conversation, all estimated;
    - the conversation is still empty (no conversation, no events): 0.

    Read backwards and stop at the anchor; with an anchor the whole conversation need not be decoded. None if the database cannot be read (not shown).
    """
    try:
        sid = (inst / SESSION_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        sid = ""
    db = inst / DB
    if not sid or not db.is_file():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    seen, chars = 0, 0
    try:
        for type_, blob in conn.execute("SELECT type, payload FROM events WHERE session_id=?"
                                        " ORDER BY seq DESC", (sid,)):
            seen += 1
            try:
                payload = json.loads(gzip.decompress(blob))
            except (OSError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if type_ == "assistant_message":
                anchor = anchor_tokens(payload)
                if anchor is not None:
                    return anchor + round(chars / CHARS_PER_TOKEN)
            chars += model_chars(type_, payload)
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not seen:
        return 0
    system = len(read_limited(inst / IDENTITY_NAME))
    tools = sum(len(read_limited(path)) for path in sorted((inst / TOOLS_DIR).glob("*.json")))
    return round((system + tools + chars) / CHARS_PER_TOKEN)


def ttl_minutes(inst: Path) -> int:
    """How long this instance's conversation may be idle before it is replaced (minutes): as written in its own `runtime/run.py`, default if unreadable."""
    try:
        m = TTL_LINE.search((inst / RUNTIME_RUN).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        m = None
    return int(m.group(1)) if m else DEFAULT_TTL_MINUTES


def session_expired(inst: Path) -> bool:
    """The current conversation will be replaced at the next wake: idle beyond TTL, already ends with a retirement note, or `ops.py fresh` was run.

    Same test as ③'s `Log.expired()` — there it is only replaced at the next wake, and until then the roster's
    "context" would still be the old conversation's number, looking as if it will be carried on. An empty conversation does not count.
    """
    if (inst / FRESH).exists() or (inst / "local/adapter-switch").exists():
        return True
    try:
        sid = (inst / SESSION_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    db = inst / DB
    if not sid or not db.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return False
    try:
        row = conn.execute("SELECT ts, type, payload FROM events WHERE session_id=?"
                           " ORDER BY seq DESC LIMIT 1", (sid,)).fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    if not row:
        return False
    ts, type_, blob = row
    if type_ == "user_note":
        try:
            if json.loads(gzip.decompress(blob)).get("kind") == "retired":
                return True
        except (OSError, ValueError, AttributeError):
            pass
    return isinstance(ts, (int, float)) and time.time() - ts > ttl_minutes(inst) * 60


def kilo(tokens) -> str:
    """Token count as `123k` (under 1000 is `<1k`, 0 is 0)."""
    if not tokens:
        return "0"
    return f"{round(tokens / 1000)}k" if tokens >= 1000 else "<1k"


def state_of(inst: Path) -> dict:
    """State of one instance directory: `status.json` + `STALLED.md` + how much is left in `inbox`."""
    state, stamp, until, data = "unknown", None, None, {}
    try:
        data = json.loads((inst / STATUS_NAME).read_text(encoding="utf-8"))
        state = str(data.get("state") or "unknown")
        stamp = data.get("since")               # when this state began; falls back to ts if an old ③ did not write it
        if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
            stamp = data.get("ts")
        until = data.get("until") if state == "hold" else None
    except (OSError, ValueError, AttributeError):
        data = {}
    stalled = (inst / STALLED_NAME).is_file()
    if state in RUNNING_STATES and not really_running(inst):
        state = "interrupted"               # the file still says running but the process is gone (shutdown / killed)
    files = visible(inst / INBOX_NAME)
    context = context_tokens(inst)
    if context is not None and state not in RUNNING_STATES and session_expired(inst):
        context = 0                         # the next wake starts a new conversation: the old number no longer counts (a turn is never switched midway, reported as usual)
    stamp = stamp if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None
    activity = last_activity(inst) if state in RUNNING_STATES + ("interrupted",) else None

    def num(key):
        value = data.get(key) if state == "backoff" and isinstance(data, dict) else None
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    return {"state": "stalled" if stalled else state,
            "ago": ago(int(time.time() - stamp) if stamp is not None else None),
            "since": stamp, "last_activity": activity, "fails": num("fails"), "next_at": num("next_at"),
            "stalled": stalled,
            "until": until if isinstance(until, (int, float)) and not isinstance(until, bool) else None,
            "inbox": len(files), "inbox_silent": silent_count(files),
            "context_tokens": context}


def role_of(path: Path) -> str:
    """`local/role` says chatbot → chatbot; otherwise having its own table = manager, none = worker."""
    try:
        if (path / "local" / "role").read_text(encoding="utf-8").strip() == "chatbot":
            return "chatbot"
    except OSError:
        pass
    return "manager" if (path / TABLE).is_file() else "worker"


def row_of(path: Path, name: str) -> dict:
    return {"name": name, "path": str(path),
            "role": role_of(path),
            "me": path == HERE, "exists": path.is_dir(), **state_of(path)}


def describe(row: dict) -> str:
    mark = HEAD_MARK if row["head"] else MEMBER_MARK
    if not row["exists"]:
        return f"{mark} {row['name']} directory is gone ({row['path']})"
    tags = [row["role"]] + (["you"] if row["me"] else [])
    state = status_text(row)
    inbox = f"inbox {row['inbox']}" + (f" ({row['inbox_silent']} will not wake)" if row["inbox_silent"] else "")
    context = f" · context {kilo(row['context_tokens'])}" if row["context_tokens"] is not None else ""
    return f"{mark} {row['name']} ({', '.join(tags)}) {state} · {inbox}{context}"


def clock(ts) -> str:
    """What time: today as `11:25`, other days as `11-04 09:00`."""
    fmt = "%H:%M" if time.strftime("%m-%d", time.localtime(ts)) == time.strftime("%m-%d") else "%m-%d %H:%M"
    return time.strftime(fmt, time.localtime(ts))


def status_text(row: dict) -> str:
    """The state part: "state + how long".

    `since` is when this state began (written by ③), so "idle 3 h" = the last turn ended 3 hours ago and "running 12 min" =
    this turn started 12 minutes ago; while running, "last activity" is reported too (latest event / streaming output / outbox time).
    """
    key = row["state"]
    word = STATE_TEXT.get(key, key)
    now = time.time()
    since = row.get("since")
    lasted = span(now - since) if since else ""
    if key == "hold" and row.get("until"):              # on hold: shows "until when"
        return f"{word} (until {time.strftime('%m-%d %H:%M', time.localtime(row['until']))})"
    if key == "unknown":
        return word
    if key == "ok":
        return word                                    # only lasts until the next tick
    if key == "request":
        parts = [f"{word} {lasted}".strip()]
        if row.get("last_activity"):
            quiet = int(now - row["last_activity"])
            parts.append(f"last activity {quiet} s ago" if quiet < 60 else f"last activity {ago(quiet)}")
        return " · ".join(parts)
    if key == "interrupted":
        if since and row.get("last_activity") and row["last_activity"] >= since:
            return f"{word} (that turn ran {span(row['last_activity'] - since)})"
        return word
    if key == "backoff":
        parts = [word]
        if row.get("fails"):
            parts.append(f"attempt {row['fails']}")
        if row.get("next_at"):
            parts.append(f"retry at {clock(row['next_at'])}" if row["next_at"] > now else "retry due")
        elif lasted:
            parts.append(lasted)
        return " · ".join(parts)
    return f"{word} {lasted}".strip()


# ── The part for the manager: does waking get through ─────────

MANAGER_MARK = "for manager: "   # start of the second part: says who it is for; workers can ignore it


def wake_info(table: Path, head: Path) -> dict:
    """For waking to get through, three things must be on: watch running, this group's scan, and the scan of the table above.

    Whether an instance gets woken depends on the switch of **the table it is registered in**: workers look at this group's
    table, the manager itself at the table above (for a top-level manager, the root table in the global directory).
    """
    home = read_pointer(head / HOME_POINTER) or read_pointer(HERE / HOME_POINTER)
    upper = (read_pointer(head / MANAGER_POINTER) or head.parent) / TABLE
    return {"home": str(home) if home else None,
            "watch": watch_of(home) if home else {"running": False, "pid": None},
            "scan": scan_of(table), "table": str(table),
            "upper_scan": scan_of(upper), "upper_table": str(upper)}


def wake_line(wake: dict) -> str:
    """One line, three items, facts only; what each means and how to turn it on is in the manager's identity file."""
    def switch(value) -> str:
        return "unreadable" if value is None else ("on" if value else "off")
    watch = "running" if wake["watch"]["running"] else "not running"
    return (f"{MANAGER_MARK}watch {watch} · group scan {switch(wake['scan'])}"
            f" · upper scan {switch(wake['upper_scan'])}")


# ── Command line ─────────────────────────────────────────────────────

USAGE = "roster.py [--json]"

HELP = f"""usage: {USAGE}

Show your group: the manager (◆) and its workers, with state, how long ago they were active, unread inbox count and
context size. A manager also sees a last line "for manager" with the three switches its workers need to wake
(watch running, group scan on, upper scan on).

  --json            machine-readable
  -h, --help        show this help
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
    opts, pos = parse_args(argv[1:], flag_opts=("--json",))
    if pos:
        sys.exit(_die(f"too many arguments: {' '.join(pos)}"))
    as_json = "--json" in opts
    table = my_table()
    if not table.is_file():
        message = f"cannot read the table you belong to: {table} (is the `local/manager` pointer broken?)"
        if as_json:
            print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 1
    head = group_head(table)                       # the group head (manager) is a member too, listed first
    rows = [row_of(head, name_of(head))]
    rows += [row_of(Path(str(e["path"])), str(e.get("name") or Path(str(e["path"])).name))
             for e in read_entries(table) if Path(str(e["path"])) != head]
    for row in rows:                               # mark the "group head" so it stands apart from the members
        row["head"] = row["path"] == str(head)
    wake = wake_info(table, head)
    if as_json:
        print(json.dumps({"ok": True, "table": str(table), "head": str(head),
                          "count": len(rows), "entries": rows, "wake": wake},
                         ensure_ascii=False, indent=2))
        return 0
    for row in rows:
        print(describe(row))
    print(wake_line(wake))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
