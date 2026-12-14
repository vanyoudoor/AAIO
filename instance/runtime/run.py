#!/usr/bin/env python3
"""run.py <instance dir> — entry point of the runtime (③): the layer between messaging and the adapter.

It **touches neither the model nor the tools**. One tick does one thing: decide whether this tick should wake the
adapter (④); if so, wake it **once**, wait until it finishes by itself, record the events it emits in the log,
send the outbox messages, and exit. It does not guess how far the adapter got internally, nor judge whether
its tools are set up — that is the adapter's business.

  new messages / last batch unfinished and retry time reached → write one user_message, call the adapter again
  should call the adapter but did not get a concurrency lock    → **write nothing** (log, budget, conversation untouched);
                                                                  try again at the next heartbeat
  should call the adapter but it said "do not call me before T" → same: write nothing; released at that time
                                                                  (see local/hold)
  called the adapter last tick but got no result                → do not resend the messages; call it once more
                                                                  (see local/inflight)
  error                                                         → this turn did not finish, **regardless of what is in
                                                                  the inbox**: errors that retrying cannot fix
                                                                  (permanent) stop and report at once; others are resent
                                                                  per the backoff table, then stop and report; a turn
                                                                  that was stopped (local/cancelled) is not resent (the
                                                                  reason also goes into inbox/ERROR.md for the model)
  either of the two above, but the conversation has expired     → start a new conversation, write a new wake that names
                                                                  the messages of the unfinished turn (only TTL / fresh
                                                                  decide whether to switch)
  empty inbox / not yet time                                    → keep the books, write status, exit

The log is local/events.db (tables sessions / events / event_blobs, kept from the predecessor project; same event
types and payloads, plus an error type). An instance can have several conversations; the current
conversation id is in local/session. When the current conversation has had no activity for more than
SESSION_TTL_MINUTES, the next wake starts a new one: the old conversation ends with a retirement note
(user_note); the first wake of the new conversation gives the full key once more and asks it to read
IDENTITY.md. **This is checked every time before calling the adapter** — new wakes, retries after an
error, and continuing after the last tick was killed are all treated the same; never mid-turn.

**It holds the instance lock and is the only writer of the database**, and the only writer of inbox/ERROR.md
and STALLED.md. For the whole turn in which it calls the adapter, **it also holds the concurrency lock** (asked
from get_lock.py in the global directory) — the adapter does not deal with limits. The scripts that do
the work are subprocesses talking over stdio only:

  adapter/run.py   the work of this turn (model + tools; tools belong to the adapter) — this script starts it
                   and collects the events it emits
  deliver.py       delivers outbox/: once at the start and once at the end of a tick; while the adapter runs, a
                   thread looks at outbox every few seconds and delivers finished new messages at once (live
                   delivery)

Events are written **here**: the adapter only emits "events to record" on stdout (the hard rule). So
whichever adapter is used, the log has the same shape.

    ./run.py <instance dir>
"""
import fcntl
import gzip
import json
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from inbox_read_evidence import head_size, last_wake, read_versions, still_version
from budget_ledger import reconcile

DELIVER = HERE / "deliver.py"                # lives next to run.py, in the instance's runtime/
ADAPTER_REL = Path("adapter") / "run.py"     # entry of ④: lives in the instance's adapter/ (copied per adapter at deploy)
HOME_POINTER = "local/home"         # pointer to the global directory: written by recruit, read by the adapter side
WORKDIR_POINTER = "local/workdir"   # pointer to the deploy directory: ④'s working directory; ③ uses it as cwd
CONFIG_POINTER = "local/config"     # which global config block to use: one line with the block name (recruit)
CONFIG_NAME = "config.toml"         # the config file in the global directory (the blocks live here)
SYSTEM_OUTBOX = "local/system-outbox"   # messages ③ itself sends go here (same constant in the delivery script)
HOLD = "local/hold"                 # written by the adapter: "do not call me before this time" (e.g. usage limit reset)
HOLD_MAX_DAYS = 8                   # further away than this is not trusted (probably corrupt): treated as absent so an instance is not frozen
LOCK_SCRIPT = "get_lock.py"         # script in the global directory that hands out concurrency locks; missing = no limit
LOCK_ERR = "local/get_lock.err"     # why there was no slot / warnings about bad reserved locks: kept for debugging
LOCK_TRIES = 3                      # how often to ask again when "it was given to me but someone took it first" (very rare)
RUN_PID = "local/run.pid"           # ③'s own pid: stop uses it to interrupt this turn
FRESH = "local/fresh"               # present = next wake starts a new conversation (written by ops.py fresh)
SWITCH_MARKER = "local/adapter-switch"  # written by recruit --switch; carries the old session id so unfinished work can continue
UNSHARE = "unshare"                 # wrapper that puts the adapter in a PID namespace (see namespace_prefix)
NO_NAMESPACE_ENV = "AAIO_TEST_NO_NAMESPACE"   # when set, start the adapter directly without a namespace (regression / debugging)
IN_NAMESPACE_ENV = "AAIO_IN_NAMESPACE"  # set for the adapter process tree when namespaced: scripts inside know
                                    # "I can neither see nor kill processes outside" (`ops.py stop` asks watch instead)

DEFAULT_TURN_MINUTES = 60   # longest an adapter call may take (may contain several model + tool rounds), minutes.
                            # **This is the only gate**: the adapter sets no timeouts of its own (a stuck
                            # connection, tool or assemble all count here). Per instance: read
                            # `turn_timeout_minutes` from the global config block it chose; default otherwise.
MAX_TURN_MINUTES = 1440     # upper bound (24 hours): guards against an absurd typo
HELPER_BACKSTOP = 60        # deliver.py
PUMP_POLL_SECONDS = 2       # live delivery: how often to look at outbox while the adapter runs (directory listing only, cheap)
PUMP_SETTLE_SECONDS = 3     # deliver a file only once its last change is this old: it may still be being written
PUMP_RETRY_SECONDS = 60     # files that could not be delivered / are not due (`after:`): no new deliver call while unchanged; retry at most this often
NO_RETRY_CLASSES = ("permanent", "limit")   # errors retrying cannot fix: stop and report at once (`limit` is the old adapter name)
RETRY_MINUTES = [1, 5, 20, 60, 180]   # waits for resending after errors and re-waking when messages were not moved; stop when used up
RETRY_UNIT_SECONDS = float(os.environ.get("AAIO_TEST_RETRY_SECONDS", "60"))   # seconds per table step; regression tests set 0
BACKLOG_MARKER = "local/reported"   # "a backlog has already been reported upward once"
CANCELLED = "local/cancelled"       # left by `ops.py stop`: "this turn is void" (records which wake of which conversation)
INFLIGHT = "local/inflight"         # "this tick is calling the adapter": left behind when ③ is SIGKILLed;
                                    # the next heartbeat sees it, knows the last tick did not finish, and calls again
REGISTRY = "registry.toml"          # present in my directory = I am a manager
DEFAULT_BUDGET = 1                  # a message without budget counts as 1
WAKE_NAMES_MAX = 20         # at most this many file names in a stall notice
SESSION_TTL_MINUTES = 50    # after this long without activity the next wake starts a new conversation (once the prompt cache expires, continuing resends the whole context at full price)

INSTANCE_DIR = ".aaio"  # the instance's belongings (scripts, inbox, log) live in this folder under the deploy directory;
                            # the model works in the deploy directory, so paths in prompts carry this prefix
KEY_NAME = "local/key"      # the full startup key; only given in the first wake message of a new conversation
SENDER_SYSTEM = "@system"   # `from:` header of things the driver writes automatically (e.g. ERROR.md)


class TurnTimeout(RuntimeError):
    """A turn ran past `turn_timeout_minutes`: ③ killed the adapter when time was up.

    A type of its own (not a plain RuntimeError) so the ERROR.md step can leave the model a note that "this
    was a timeout" — not a wrong approach, the turn just did not finish.
    """

# Wake message: only says "new messages, read identity"; **the first one of a new conversation** gives the full key once.
# Every adapter needs only these two sentences — black-box adapters follow them too.
WAKE_TEXT = "key:{key}. Read {d}/IDENTITY.md; there are new messages in {d}/inbox. This turn may take at most {limit} minutes."
WAKE_TEXT_OLD = "There are new messages in {d}/inbox. This turn may take at most {limit} minutes."
RETIRE_TEXT = "This conversation is retired: no activity for more than {ttl} minutes; work continues in new conversation {next}."
WAKE_STILL = "{names} from the last wake is still in the inbox: its content was not seen in tool output; please read it in full (it is archived automatically once read)."
WAKE_UNFINISHED = "The last turn did not finish; continue it: its messages were {names} (read ones are in {d}/inbox/read/)."
STALLED_TEXT = """# Instance stalled

{why}

Still in {d}/inbox: {names}

It resumes automatically when a new file appears in {d}/inbox; you can also move or delete the files above.
"""
BACKLOG_TEXT = """to: .
budget: 1
type: note

(Backlog report: I have stalled and need you to take a look.)

{why}
"""
ERROR_FILE = "ERROR.md"     # the error note in the inbox for the model (appended)
ERROR_NOTE = """# The last tick failed

This is error number {n} in a row in the log (class: `{cls}`):

    {message}

`error` events are not sent to the model, so this note says it: what is resent after an error is the same
request as before the error — the same approach will likely give the same result.
"""
ERROR_TIMEOUT_HINT = """
(This was a **timeout**, not a wrong approach: the last turn was interrupted when it hit the time limit. What was
already written to `outbox/` is still delivered; changes may already be in files — continue, do not start over.)
"""
MAX_EVENT_BYTES = 1024 * 1024   # larger full payloads go to event_blobs

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id          TEXT PRIMARY KEY,
  workspace   TEXT NOT NULL,
  title       TEXT,
  created_at  INTEGER NOT NULL,
  updated_at  INTEGER NOT NULL,
  status      TEXT NOT NULL DEFAULT 'active'
);
CREATE TABLE IF NOT EXISTS events (
  session_id  TEXT NOT NULL REFERENCES sessions(id),
  seq         INTEGER NOT NULL,
  ts          INTEGER NOT NULL,
  type        TEXT NOT NULL,
  payload     BLOB NOT NULL,
  PRIMARY KEY (session_id, seq)
);
CREATE TABLE IF NOT EXISTS event_blobs (
  session_id  TEXT NOT NULL REFERENCES sessions(id),
  seq         INTEGER NOT NULL,
  blob        BLOB NOT NULL,
  created_at  INTEGER NOT NULL,
  PRIMARY KEY (session_id, seq)
);
"""


# ── Log ──────────────────────────────────────────────────────────────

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


NO_PROC = not sys.platform.startswith("linux")   # no /proc, PID namespaces or subreaper (macOS)


def _ps_rows() -> list:
    """[(pid, ppid, start time)] from one `ps -axo`; empty list if it cannot be asked."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart="], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2].strip()))
    return rows


def tree_snapshot(roots) -> dict:
    """All descendants of `roots` → start time (excluding roots themselves and this process).

    Fallback outside Linux: without a PID namespace, grandchildren in their own session are not in the
    process group, so record them by ppid while their parents still exist; the start time tells whether a pid was reused.
    """
    kids: dict = {}
    for pid, ppid, start in _ps_rows():
        kids.setdefault(ppid, []).append((pid, start))
    found: dict = {}
    todo = [int(r) for r in roots]
    me = os.getpid()
    while todo:
        for pid, start in kids.get(todo.pop(), ()):
            if pid not in found and pid != me:
                found[pid] = start
                todo.append(pid)
    return found


def kill_snapshot(snap: dict) -> None:
    """SIGKILL each process in a `tree_snapshot`; skip those whose start time differs (pid reused)."""
    if not snap:
        return
    now = {pid: start for pid, _, start in _ps_rows()}
    for pid, start in snap.items():
        if now.get(pid) == start:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def encode(payload: dict) -> bytes:
    return gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def decode(conn, sid: str, seq: int, blob: bytes) -> dict:
    payload = json.loads(gzip.decompress(blob))
    if payload.get("_blob_ref"):
        row = conn.execute("SELECT blob FROM event_blobs WHERE session_id=? AND seq=?",
                           (sid, seq)).fetchone()
        if row:
            return json.loads(gzip.decompress(row[0]))
    return payload


class Log:
    """Event stream of the current conversation. One event = one transaction: either fully stored or not at all."""

    def __init__(self, inst: Path):
        self.inst = inst
        self.conn = sqlite3.connect(inst / "local" / "events.db", timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        self.sid = self.current_session()
        self.events = self.read_events(self.sid)

    def read_events(self, sid: str) -> list[dict]:
        rows = self.conn.execute("SELECT seq, ts, type, payload FROM events WHERE session_id=?"
                                 " ORDER BY seq", (sid,)).fetchall()
        return [{"seq": r[0], "ts": r[1], "type": r[2],
                 "payload": decode(self.conn, sid, r[0], r[3])} for r in rows]

    def current_session(self) -> str:
        pointer = self.inst / "local" / "session"
        try:
            sid = pointer.read_text(encoding="utf-8").strip()
        except OSError:
            sid = ""
        if sid and self.conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
            return sid
        sid = self.new_session()
        self.conn.commit()
        write_atomic(pointer, sid + "\n")
        return sid

    def new_session(self) -> str:
        """Insert a conversation row without committing (the caller commits it with other writes)."""
        sid, now = uuid.uuid4().hex, int(time.time())
        self.conn.execute("INSERT INTO sessions(id, workspace, created_at, updated_at)"
                          " VALUES(?, ?, ?, ?)", (sid, str(self.inst), now, now))
        return sid

    def expired(self) -> bool:
        """The current conversation should be replaced: inactive too long, or a retirement note is already written (switch interrupted)."""
        if not self.events:
            return False
        last = self.events[-1]              # every role switches by TTL, chatbot too (it once did not switch by time)
        return is_retired(last) or time.time() - last["ts"] > SESSION_TTL_MINUTES * 60

    def switch(self, reason: str = "") -> None:
        """Switch to a new conversation: the new conversation row and the retirement note at the end of the old one are
        committed in one transaction, then the pointer is updated.

        If killed after the commit and before the pointer update, the next run sees the old conversation ending with a
        retirement note and continues into the still-empty new conversation named there instead of creating another.
        """
        last = self.events[-1]
        nxt = last["payload"].get("next") if is_retired(last) else None
        if not (nxt and self.conn.execute("SELECT 1 FROM sessions WHERE id=?", (nxt,)).fetchone()
                and not self.conn.execute("SELECT 1 FROM events WHERE session_id=?", (nxt,)).fetchone()):
            nxt = self.new_session()
        if is_retired(last):
            self.conn.commit()
        else:
            self.conn.execute("UPDATE sessions SET status='retired' WHERE id=?", (self.sid,))
            text = (f"This conversation is retired: {reason}; work continues in new conversation {nxt}." if reason else
                    RETIRE_TEXT.format(ttl=SESSION_TTL_MINUTES, next=nxt))
            self.append("user_note", {"kind": "retired", "next": nxt, "text": text})
        write_atomic(self.inst / "local" / "session", nxt + "\n")
        self.sid = nxt
        self.events.clear()         # clear in place: references held by callers now refer to the new conversation

    def append(self, type_: str, payload: dict) -> dict:
        seq = self.events[-1]["seq"] + 1 if self.events else 1
        now = int(time.time())
        blob = encode(payload)
        try:
            if len(blob) > MAX_EVENT_BYTES:
                self.conn.execute("INSERT OR REPLACE INTO event_blobs(session_id, seq, blob, created_at)"
                                  " VALUES(?, ?, ?, ?)", (self.sid, seq, blob, now))
                blob = encode({"_blob_ref": True, "truncated": True})
            self.conn.execute("INSERT INTO events(session_id, seq, ts, type, payload)"
                              " VALUES(?, ?, ?, ?, ?)", (self.sid, seq, now, type_, blob))
            self.conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, self.sid))
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        event = {"seq": seq, "ts": now, "type": type_, "payload": payload}
        self.events.append(event)
        return event


def is_retired(event: dict) -> bool:
    return event["type"] == "user_note" and event["payload"].get("kind") == "retired"


# ── Small helpers ────────────────────────────────────────────────────

def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def workdir(inst: Path) -> Path:
    """④'s working directory = **the deploy directory** (`local/workdir` pointer, written by recruit).

    Same rule as on the adapter side (`adapters/claude/run.py`): use the pointer if
    present; otherwise take the parent per the `.aaio` layout (the instance dir itself for the old layout).
    ③ uses it as cwd when starting ④ — that makes "cwd = the model's working directory" in INTERFACE.md true,
    and the cwd is the same whether started by hand, by watch or by the observer. Falls back if the target is gone (so `Popen` does not raise).
    """
    try:
        where = Path((inst / WORKDIR_POINTER).read_text(encoding="utf-8").strip())
    except OSError:
        where = None
    if where and where.is_dir():
        return where
    fallback = inst.parent if inst.name == INSTANCE_DIR else inst
    return fallback if fallback.is_dir() else inst


def block_name(inst: Path) -> str:
    """Block name from the `local/config` pointer; empty string if none (= first block). Same pointer the adapters use."""
    try:
        return (inst / CONFIG_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def config_block(inst: Path) -> dict:
    """The global config block the instance chose (same rule as the adapters): `local/config` names it, empty = first block.
    Empty if unreadable. The runtime itself only reads `turn_timeout_minutes` from it."""
    try:
        home = Path((inst / HOME_POINTER).read_text(encoding="utf-8").strip())
        cfg = tomllib.loads((home / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    blocks = {k: v for k, v in cfg.items() if k.startswith("config") and isinstance(v, dict)}
    name = block_name(inst)
    return (blocks.get(name) or {}) if name else next(iter(blocks.values()), {})


def turn_seconds(inst: Path) -> float:
    """Timeout of one adapter call (seconds): `turn_timeout_minutes` from the global config block the instance chose.

    Same block rule as the adapters: the `local/config` pointer names the block, empty = first block (`config*` tables).
    Missing / not positive / too large → the default (`DEFAULT_TURN_MINUTES`) or the cap (`MAX_TURN_MINUTES`).
    """
    raw = config_block(inst).get("turn_timeout_minutes")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return DEFAULT_TURN_MINUTES * 60
    return min(float(raw), MAX_TURN_MINUTES) * 60


def write_if_changed(path: Path, text: str) -> None:
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    write_atomic(path, text)


def visible_files(d: Path) -> list[Path]:
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir()
                  if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp"))


def message_budget(path: Path) -> int:
    """Budget of a message: as written in its header, 1 if absent. Only the header is read (see `head_size`)."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return DEFAULT_BUDGET
    text = "\n".join(lines[:head_size(lines)])
    m = re.search(r"^budget:\s*(\d+)\s*$", text, re.M)
    return int(m.group(1)) if m else DEFAULT_BUDGET


def wake_files(inst: Path) -> list:
    """Files in the inbox that **wake** the instance: `budget: 0` ones are only notes and do not count as work.
    For a chatbot, `from: @system` ones do not count either (ERROR.md etc. are not sent to it)."""
    chat = is_chatbot(inst)
    return [p.name for p in visible_files(inst / "inbox")
            if message_budget(p) > 0 and not (chat and from_system(p))]


# ── chatbot: the model sees what it would see chatting directly ──

ROLE_POINTER = "local/role"         # written by recruit: `chatbot`; absent = normal instance (manager / worker)
CHAT_TIME = "%Y-%m-%d %H:%M"        # time shown before each message (file mtime = time of delivery)
CHAT_ATTACH = "Attachment: {path}"  # attachments become one line each after the body


def is_chatbot(inst: Path) -> bool:
    try:
        return (inst / ROLE_POINTER).read_text(encoding="utf-8").strip() == "chatbot"
    except OSError:
        return False


def message_head(path: Path) -> tuple[list, list]:
    """→ (header lines, remaining body lines)."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], []
    n = head_size(lines)
    return lines[:n], lines[n:]


def from_system(path: Path) -> bool:
    """Written by the driver / system (`from: @system`, e.g. ERROR.md, UPGRADE.md)."""
    head, _ = message_head(path)
    return any(re.match(rf"^from:\s*{re.escape(SENDER_SYSTEM)}\s*$", line) for line in head)


def chat_files(inst: Path) -> list[Path]:
    """What a chatbot sends this time: everything in the inbox except system messages (notes included)."""
    return [p for p in visible_files(inst / "inbox") if not from_system(p)]


def chat_text(paths: list[Path]) -> str:
    """Join several messages into one: drop headers, prefix each with its time, attachments as `Attachment: <path>` after the body."""
    parts = []
    for path in paths:
        head, body = message_head(path)
        try:
            when = time.strftime(CHAT_TIME, time.localtime(path.stat().st_mtime))
        except OSError:
            when = ""
        text = "\n".join(body).strip()
        attach = [line.split(":", 1)[1].strip() for line in head
                  if line.startswith("attach:") and line.split(":", 1)[1].strip()]
        lines = [f"[{when}]"] if when else []
        if text:
            lines.append(text)
        lines += [CHAT_ATTACH.format(path=a) for a in attach]
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def move_to_read(inst: Path, path: Path) -> bool:
    """Move into `inbox/read/`; if a file with that name exists with different content, add `-2` instead of overwriting."""
    done = inst / "inbox" / "read"
    done.mkdir(parents=True, exist_ok=True)
    target, n = done / path.name, 2
    while target.exists():
        try:
            if target.read_bytes() == path.read_bytes():
                break
        except OSError:
            pass
        target = done / f"{path.stem}-{n}{path.suffix}"
        n += 1
    try:
        os.replace(path, target)
    except OSError:
        return False
    return True


def owns_table(inst: Path) -> bool:
    """Am I a manager — the test is "my directory has a registry of my workers"."""
    return (inst / REGISTRY).is_file()


def report_backlog(inst: Path, why: str) -> None:
    """Report upward once when retries are used up: a worker sends `to: .`; a manager only writes STALLED.md.

    Written to `local/system-outbox/`, not `outbox/`: that is where ③ sends its own messages, delivered with
    the message's own `budget: 1`; in `outbox/`, the model's `budget` can only be lowered and this one would become 0.

    **Reported only once per run of consecutive failures** (marker kept locally, cleared after a successful turn); then wait for new messages.
    """
    if owns_table(inst):
        return
    if is_chatbot(inst) and read_pointer_path(inst / "local" / "manager") == read_pointer_path(inst / "local" / "home"):
        return                          # a top-level chatbot has nobody above it: like a top-level manager, only STALLED.md
    marker = inst / BACKLOG_MARKER
    if marker.exists():
        return
    (inst / SYSTEM_OUTBOX).mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    write_atomic(inst / SYSTEM_OUTBOX / f"backlog-{stamp}.md", BACKLOG_TEXT.format(why=why))
    write_atomic(marker, stamp + "\n")


def read_pointer_path(path: Path):
    try:
        return Path(path.read_text(encoding="utf-8").strip()).resolve()
    except OSError:
        return None


ERROR_LOCK = threading.Lock()


def report_error(inst: Path, text: str, wake: bool = True) -> None:
    """**Append** a note for the model to `inbox/ERROR.md`.

    Appended rather than overwritten: several failures before it is read all stay visible in one file. The model
    `mv`s it into `read/` after reading, so the same file does not grow forever.

    The `from: @system` header is written only **the first time** (`@` = outside the instances; the model sees
    at once that the driver wrote it and does not reply as if from an instance); with `wake=False` the header gets an
    extra `budget: 0` line (a note only, not work — used for tick-level failures so a notice does not override the
    backoff). `budget` is only read from the first lines, so **the first entry decides**.
    """
    path = inst / "inbox" / ERROR_FILE
    with ERROR_LOCK:                # the live-delivery thread writes too
        if path.exists():
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n" + text)
            return
        head = f"from: {SENDER_SYSTEM}\n" + ("" if wake else "budget: 0\n")
        write_atomic(path, head + f"receipt-id: {uuid.uuid4().hex}\n\n" + text)


def note_error(inst: Path, payload: dict, fails: int, timeout: bool = False) -> None:
    """Append "why the last tick failed" to `inbox/ERROR.md`, **for the model**.

    The `error` event itself is not shown to the model (contract `to_model: false`, "what is resent after an error is
    the request from before it"), so the model only knows "my tool call got no result", not whether it was an
    upstream 500 or a timeout kill. This note fills that gap: the identity file says `from: @system` is "an error
    written by the driver", and the model acts on it.

    With `timeout=True` (this tick was interrupted by the timeout) `ERROR_TIMEOUT_HINT` is added: it says plainly
    that it was a timeout, the turn was cut short, continue rather than start over — otherwise the model takes
    "resend" to mean "the last result was lost, do it all again".
    """
    text = ERROR_NOTE.format(n=fails, cls=payload.get("class") or "?",
                             message=payload.get("message") or "")
    if timeout:
        text += ERROR_TIMEOUT_HINT
    report_error(inst, text, wake=False)


# Switching between states of the same class does not reset `since`: done → idle both count "since the last
# turn ended", error → backing off both count "since the error". Unlisted states are their own class; `request` (running) resets every turn.
STATUS_GROUPS = {"ok": "idle", "idle": "idle", "error": "error", "backoff": "error"}


def set_status(inst: Path, state: str, **extra) -> None:
    """Write `local/status.json`: `state`, `ts` (time of this write), `since` (time this kind of state began).

    ③ writes it every tick (even when unchanged), so `ts` only means "last looked at"; for "idle for how long" and
    "how long has this turn run" the roster / observer use `since`: read the old file first and keep it within the same class.
    """
    path = inst / "local" / "status.json"
    now = round(time.time(), 3)
    since = now
    if state != "request":
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = None
        if (isinstance(old, dict) and isinstance(old.get("since"), (int, float))
                and STATUS_GROUPS.get(old.get("state"), old.get("state")) == STATUS_GROUPS.get(state, state)):
            since = old["since"]
    write_atomic(path, json.dumps({"state": state, "ts": now, "since": since, **extra}, ensure_ascii=False))


def backoff_info(events: list) -> dict:
    """Backoff reading: consecutive failures (`fails`) and retry time per the backoff table (`next_at`) — same algorithm as `decide()`."""
    last = events[-1] if events else None
    if not last:
        return {}
    if last["type"] == "error":
        n = consecutive_errors(events)
        idx = n - 1
    else:
        wake = last_wake(events)
        idx = wake["payload"].get("attempt", 0) if wake else 0
        n = idx + 1
    out = {"fails": n}
    if 0 <= idx < len(RETRY_MINUTES):
        out["next_at"] = round(last["ts"] + RETRY_MINUTES[idx] * RETRY_UNIT_SECONDS, 3)
    return out


def settle_status(inst: Path, state: str, backoff: dict | None = None) -> None:
    """Write the state at the end of a tick. **If there is an unexpired note (`local/hold`), write "on hold"**, along
    with until when and why (read by roster / observer) — whatever this tick computed, error or backoff.

    On the tick that hits a usage limit, the adapter reports an error and leaves the note; on the next ticks
    `decide()` sees the trailing error first, is still backing off, and never gets to the note. Written literally, the
    first minute or two would show "error" / "backing off", while in fact from that moment on "it cannot run until
    then". Only the display changes: backoff and retries still follow `decide()`, nothing skipped.
    """
    hold = read_hold(inst) if state in ("hold", "error", "backoff") else None
    extra = hold or (dict(backoff) if state == "backoff" and backoff else {})
    set_status(inst, "hold" if hold else state, **extra)


def read_hold(inst: Path):
    """The adapter's "do not call me before this time": `{"until": timestamp, "reason": "…"}`; None if absent / expired / untrustworthy.

    **Who writes it, and why**: only the adapter knows when it cannot run (claude hit a usage limit and the error
    carries the reset time) — specific to that adapter; ③ does not and should not understand it. But **whether to
    start the adapter is decided only here in ③**, so the adapter just leaves this note and ③ checks it before
    calling: not yet due → do not call this tick (write nothing, as when no concurrency lock was obtained); due →
    remove the note and carry on. It changes nothing in `decide()`: with watch stopped nothing runs,
    `budget: 0` still is not work, backoff still counts.

    Expired, corrupt or absurdly distant ones (beyond `HOLD_MAX_DAYS`) are treated as absent and deleted — better to try once too early.
    """
    path = inst / HOLD
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        until = data["until"]
    except (OSError, ValueError, KeyError, TypeError):
        if path.exists():
            path.unlink(missing_ok=True)
        return None
    now = time.time()
    if (isinstance(until, bool) or not isinstance(until, (int, float))
            or until <= now or until > now + HOLD_MAX_DAYS * 86400):
        path.unlink(missing_ok=True)
        return None
    return {"until": float(until), "reason": str(data.get("reason") or "")}


def kill_tree(pid: int) -> None:
    """SIGTERM first (gives the script a chance to clean up), then SIGKILL the **process group**; **do not give up just because the leader exited first**.

    When the adapter runs in a PID namespace (see namespace_prefix), the process here is the outer `unshare`: it
    ignores SIGTERM, and only the final SIGKILL takes every process in the namespace with it (the adapter, the claude
    it started, claude's bash grandchildren in their own session). Without a namespace SIGTERM is enough for the
    adapter to exit, but the SIGKILL must still be sent — its process group may still contain a claude started by the
    adapter (this used to `return` once the leader was gone, so that SIGKILL was never sent and claude stayed behind).
    """
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return
    leader = pgid == pid                 # only act on the whole group once it is confirmed to be the leader
    stray = tree_snapshot([pid]) if NO_PROC else {}   # no PID namespace: record the whole tree first
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    for _ in range(20):
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
    if NO_PROC:
        stray.update(tree_snapshot([pid, *stray]))   # include ones started during cleanup
    if leader:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    kill_snapshot(stray)                 # descendants in their own session, outside the group (only non-Linux has any)


def is_ours(pid, marker: str) -> bool:
    try:
        cmdline = proc_cmdline(pid)
    except (OSError, TypeError, ValueError):
        return False
    return marker in cmdline


# ── Event contract ─────────────────────────────────────────────
#
# Only ③ writes the log, but which events to record is emitted by ④. ③ used to accept everything — a different
# adapter could write things into the database that break the contract (shown as question marks in the observer,
# garbage to assemble). Now each event is checked against the contract before it is stored: **non-conforming events
# are not written, and the tick is judged an error** (see read_adapter).
#
# The rules are copied from the required fields in `adapters/contract/events.json` — ③ only brings run.py/deliver.py
# into the instance and cannot read that file, so a copy lives here; change both together when the contract changes
# (the "nobody adds fields on their own" rule in `contract/README.md`). Types are checked roughly; corner cases such as
# Python's `bool` being an `int` subclass are not pursued.

EVENT_REQUIRED = {
    "user_message": {"text": str},
    "tool_result": {"tool_use_id": str, "inline": str, "is_error": bool, "name": str},
    "assistant_message": {"blocks": list},
    "error": {"class": str, "message": str},
    "user_note": {"kind": str, "text": str},
}
BLOCK_REQUIRED = {
    "thinking": {"kind": str, "provider": str, "model": str, "opaque_b64": str},
    "text": {"kind": str, "text": str},
    "tool_use": {"kind": str, "id": str, "name": str, "input": dict},
}
KIND_NAMES = {str: "string", list: "array", dict: "object", bool: "boolean", int: "integer"}


def missing_fields(where: str, obj, want: dict) -> str:
    """Are the required fields present with the right types. Returns "" or a plain-language sentence."""
    if not isinstance(obj, dict):
        return f"{where} is not an object"
    for field, kind in want.items():
        if field not in obj:
            return f"{where} is missing field {field}"
        value = obj[field]
        if kind is bool:
            ok = isinstance(value, bool)
        elif kind is int:
            ok = isinstance(value, int) and not isinstance(value, bool)
        else:
            ok = isinstance(value, kind)
        if not ok:
            return f"{where}.{field} has the wrong type (expected {KIND_NAMES[kind]})"
    return ""


def check_event(event) -> str:
    """Does an event conform to the contract: `""` = conforms, otherwise a plain-language sentence (used as the error message)."""
    problem = missing_fields("event", event, {"type": str, "payload": dict})
    if problem:
        return problem
    type_, payload = event["type"], event["payload"]
    want = EVENT_REQUIRED.get(type_)
    if want is None:
        return f"unknown event type {type_!r} (the contract only has {', '.join(EVENT_REQUIRED)})"
    problem = missing_fields(type_, payload, want)
    if problem:
        return problem
    for i, part in enumerate(payload["blocks"] if type_ == "assistant_message" else []):
        kind = part.get("kind") if isinstance(part, dict) else None
        block_want = BLOCK_REQUIRED.get(kind)
        if block_want is None:
            return f"{type_}.blocks[{i}] has an unknown kind: {kind!r}"
        problem = missing_fields(f"{type_}.blocks[{i}]", part, block_want)
        if problem:
            return problem
    return ""


def event_contract_failed(result: dict, bad: list) -> dict:
    """④ emitted events that break the contract: this tick fails, and the reason is written for the model.

    If its own `result` is already an error, keep it (closer to the real cause); otherwise replace it with a `permanent` one.
    """
    if not result.get("ok") and result.get("error"):
        return result
    detail = "; ".join(bad[:3]) + (f" and {len(bad) - 3} more" if len(bad) > 3 else "")
    return {"ok": False, "cleanup": result.get("cleanup") or [],
            "error": {"class": "permanent",
                      "message": f"the adapter emitted events that break the contract; they were not logged: {detail}"}}


# ── Subscripts ───────────────────────────────────────────────────────

def spawn(inst: Path, script: Path, payload, timeout: float) -> tuple[int, str, str]:
    """Run a subscript: payload via stdin; returns (exit code, stdout, this run's stderr).

    stderr is appended to local/<name>.err; while running, its pid is kept in local/<name>.pid so that if this run
    is killed, the next run can clean up orphans. On timeout it is killed and TimeoutExpired is raised.
    """
    stem = script.stem
    pid_file = inst / "local" / f"{stem}.pid"
    data = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    err_path = inst / "local" / f"{stem}.err"
    with open(err_path, "ab") as err:
        start = err.tell()
        proc = subprocess.Popen([sys.executable, str(script), str(inst)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=err, start_new_session=True)
        write_atomic(pid_file, str(proc.pid))
        try:
            stdout, _ = proc.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc.pid)
            proc.communicate()
            raise
        finally:
            pid_file.unlink(missing_ok=True)
    with open(err_path, "rb") as err:
        err.seek(start)
        stderr = err.read().decode("utf-8", "replace")
    return proc.returncode, stdout.decode("utf-8", "replace"), stderr


def last_json(stdout: str):
    """A subscript's response is the last JSON line of stdout; raises ValueError if there is none."""
    lines = stdout.strip().splitlines()
    if not lines:
        raise ValueError("no output")
    return json.loads(lines[-1])


def helper(inst: Path, script: Path, payload=None, timeout: float = HELPER_BACKSTOP) -> dict:
    """Call a subscript. If it fails, this turn fails: raise, and main writes ERROR.md."""
    try:
        code, stdout, stderr = spawn(inst, script, payload, timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{script.name} did not return within {timeout} seconds and was terminated") from None
    try:
        return last_json(stdout)
    except ValueError:
        raise RuntimeError(f"{script.name} gave no result (exit code {code})\n{stderr[-2000:]}") from None


ABORT_TIMEOUT = 30                  # longest one cleanup note may run (seconds)
ABORT_ERR = "local/abort.err"       # output / failures of cleanup commands go here and affect nothing else


def current_session_id(inst: Path) -> str:
    try:
        return (inst / "local" / "session").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def run_abort_notes(inst: Path) -> list[str]:
    """Run the **cleanup notes** `local/*.abort` left by the adapter, deleting each after running it.

    **Whoever starts something that killing the namespace cannot reach writes a note** (e.g. a wrapper starting pi in
    a container via `podman --url`): before starting, write `$AAIO_INST/local/<name>.abort` —
    `{"argv": [...], "env": {...}}` — and delete it on normal completion. When starting the adapter the runtime sets
    two environment variables, `AAIO_INST` and `AAIO_SESSION` (inherited by everything the adapter starts).
    **Everywhere the adapter is killed** — after an interrupted / timed-out turn, the leftover cleanup at the start of
    each tick (`kill_orphans`), `ops.py stop` — this runs outside the namespace.
    Failures are only logged to `local/abort.err`. Returns the names of the notes that ran.
    """
    done = []
    for note in sorted((inst / "local").glob("*.abort")):
        try:
            data = json.loads(note.read_text(encoding="utf-8"))
            argv = [str(a) for a in data["argv"]]
            extra = {str(k): str(v) for k, v in (data.get("env") or {}).items()}
        except (OSError, ValueError, KeyError, TypeError):
            argv, extra = [], {}
        note.unlink(missing_ok=True)            # delete first: if the command itself hangs, do not rerun it every tick
        if not argv:
            continue
        env = {k: v for k, v in os.environ.items() if k != IN_NAMESPACE_ENV}
        env.update(extra)
        try:
            with open(inst / ABORT_ERR, "ab") as err:
                err.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {note.name}: {argv}\n".encode("utf-8"))
                err.flush()
                subprocess.run(argv, cwd=str(inst), env=env, stdin=subprocess.DEVNULL,
                               stdout=err, stderr=err, timeout=ABORT_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            with open(inst / ABORT_ERR, "ab") as err:
                err.write(f"  failed: {type(e).__name__}: {e}\n".encode("utf-8"))
        done.append(note.name)
    return done


def kill_orphans(inst: Path) -> None:
    """When the last tick was killed, subscripts (adapter, tools, delivery) may still be running; nobody wants their responses now.

    The test is the pid file (local/*.pid) + the /proc command line still naming this instance. After killing, run
    the adapter's cleanup notes (`local/*.abort`) — this is the catch-up after the runtime itself was killed or the machine rebooted.
    """
    for pid_file in sorted((inst / "local").glob("*.pid")):
        if pid_file.name == Path(RUN_PID).name:
            continue                        # run.pid is ③ itself; do not kill yourself
        try:
            pid = int(pid_file.read_text())
        except (OSError, ValueError):
            pid = 0
        if pid and is_ours(pid, str(inst)):
            kill_tree(pid)
        pid_file.unlink(missing_ok=True)
    run_abort_notes(inst)


def deliver_outbox(inst: Path, min_age: float = 0) -> None:
    """Deliver the outbox once. `min_age` (seconds): leave files whose last change is younger than this (live delivery)."""
    report = helper(inst, DELIVER, {"min_age": min_age} if min_age else None).get("report")
    if report:
        report_error(inst, report)


def outbox_snapshot(inst: Path) -> dict:
    """Files waiting in outbox → last modification time (ns). Chosen the same way as deliver.py's `visible_files`."""
    try:
        with os.scandir(inst / "outbox") as it:
            return {e.name: e.stat().st_mtime_ns for e in it
                    if not e.name.startswith(".") and not e.name.endswith(".tmp") and e.is_file()}
    except OSError:
        return {}


class OutboxPump(threading.Thread):
    """Live delivery: during the whole turn in which the adapter runs, look at outbox every `PUMP_POLL_SECONDS` seconds.

    The outbox used to be delivered only at the start and end of a tick; while a turn runs ③ holds the instance lock
    and every other run.py started by watch exits at once — so messages written mid-turn waited until the whole turn
    finished (up to the turn's time limit).

    · A look = list the directory (names + mtimes), no reading of contents; negligible CPU.
    · Something **new** (name or mtime not seen before) whose last change is at least `PUMP_SETTLE_SECONDS` old →
      call deliver.py once (with `min_age`, so it also leaves freshly written files alone).
    · Files left because delivery failed / `after:` is not due are not retried while unchanged; at most one fallback every `PUMP_RETRY_SECONDS`.
    · Delivery errors (deliver.py crashed, timed out) do not interrupt the turn: swallowed; the final delivery comes anyway and reports them.

    After `stop()`, wait for it to exit before the final delivery: only one deliver.py runs at a time.
    """

    def __init__(self, inst: Path):
        super().__init__(name="outbox-pump", daemon=True)
        self.inst = inst
        self.halt = threading.Event()

    def run(self) -> None:
        tried, last = set(), 0.0
        while not self.halt.wait(PUMP_POLL_SECONDS):
            files = outbox_snapshot(self.inst)
            if not files:
                continue
            now = time.time()
            ready = {(n, m) for n, m in files.items() if now - m / 1e9 >= PUMP_SETTLE_SECONDS}
            if not ready or (ready <= tried and now - last < PUMP_RETRY_SECONDS):
                continue
            tried, last = ready, now
            try:
                deliver_outbox(self.inst, PUMP_SETTLE_SECONDS)
            except Exception:
                pass                        # the final delivery tries again and reports real problems there

    def stop(self) -> None:
        self.halt.set()
        self.join(HELPER_BACKSTOP + 5)      # let an ongoing delivery finish (deliver.py has its own timeout)


# ── Concurrency lock: take one before calling the adapter, hold it for the whole turn ──
#
# Locks are handed out by `get_lock.py` in the global directory; this process holds one with `flock` and returns it
# when the adapter finishes. If the process exits or crashes the kernel releases it — nobody has to clean up.
# **Lock first, then write the log**: if no lock is obtained this tick leaves no trace, the next tick's `decide()`
# sees exactly the same thing, judges again and tries again.

class _NoLock:
    """Null lock when the global directory has no get_lock.py: no limit, so it is always obtained."""

    def release(self) -> None:
        pass


class _Lock:
    """The lock being held: releasing = closing the fd (the kernel releases it)."""

    def __init__(self, handle):
        self.handle = handle

    def release(self) -> None:
        try:
            self.handle.close()
        except OSError:
            pass


def take_lock(inst: Path):
    """Ask `get_lock.py` in the global directory for a lock and hold it with `flock`. Returns None if there is no slot (not an error)."""
    try:
        home = Path((inst / HOME_POINTER).read_text(encoding="utf-8").strip())
    except OSError:
        return _NoLock()                  # global directory unknown: treat as unlimited so it is never stuck busy
    script = home / LOCK_SCRIPT
    if not script.is_file():
        return _NoLock()
    for _ in range(LOCK_TRIES):
        proc = subprocess.run([sys.executable, str(script), str(inst)],
                              capture_output=True, text=True)
        if proc.stderr.strip():
            try:
                with open(inst / LOCK_ERR, "a", encoding="utf-8") as err:
                    err.write(proc.stderr)
            except OSError:
                pass
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            info = json.loads(proc.stdout.strip().splitlines()[-1])
            path = Path(info["lock"])
        except (ValueError, KeyError):
            return None
        try:
            handle = open(path, "r+")
        except OSError:
            try:
                handle = open(path, "a+")
            except OSError:
                continue
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            continue                      # very rare: someone took it first; ask again
        try:                              # write a "who holds it" line (for people; the file lock is the truth)
            handle.seek(0)
            handle.truncate()
            handle.write(f"{info.get('group', '')}\t{info.get('instance', '')}\t{inst}"
                         f"\t{os.getpid()}\t{time.time():.3f}\n")   # fractional: get_lock uses it to tell "taken after being handed out"
            handle.flush()
        except OSError:
            pass
        return _Lock(handle)
    return None


# ── Starting the adapter: wrapped in a PID namespace (the "killing one pid is enough") ──

_NAMESPACE_PREFIX = None            # cache: the unshare arguments for the namespace; None = not probed yet; [] = not possible


def _unshare_works(head: list) -> bool:
    """Can this unshare argument set really create a namespace (run `/bin/true` once and check the exit code)."""
    try:
        return subprocess.run(head + ["--", "/bin/true"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _pick_namespace() -> list:
    if os.environ.get(NO_NAMESPACE_ENV):
        return []
    if not shutil.which(UNSHARE):
        return []
    tail = ["--pid", "--fork", "--mount-proc", "--kill-child"]
    for head in ([UNSHARE, f"--map-user={os.getuid()}", f"--map-group={os.getgid()}"],
                 [UNSHARE, "--map-root-user"]):
        if _unshare_works(head + tail):
            return head + tail + ["--"]
    return []


def namespace_prefix() -> list:
    """unshare arguments to prefix when starting the adapter; empty list if not possible (falls back to a direct start).

    Why: killing "the outer process" then takes every process inside with it. unshare is the parent of the namespace's
    init; once it is SIGKILLed, `--kill-child` makes PID 1 inside die too, and the kernel SIGKILLs everything in the
    namespace (the adapter, the claude it started, claude's bash grandchildren in their own session). So
    "interrupt a turn" reduces to "kill this one pid", with no need to identify what is inside.

    First try mapping the current user to itself (`--map-user`/`--map-group`; inside you are still you); old
    util-linux without these options falls back to `--map-root-user` (root inside); if neither works, start directly
    (on that fallback path kill relies on the process group and cannot reach grandchildren in their own session).
    Setting `AAIO_TEST_NO_NAMESPACE` skips all of this.
    """
    global _NAMESPACE_PREFIX
    if _NAMESPACE_PREFIX is None:
        _NAMESPACE_PREFIX = _pick_namespace()
    return _NAMESPACE_PREFIX


def turn_prompt(events: list[dict]) -> str:
    """What this turn feeds the model: the latest wake (`user_message`) of the current conversation.

    A retry (no new wake written this tick) resends the same one. Passed to the adapter on stdin (`turn_input`), so
    adapters never read the log — its schema stays in this file.
    """
    for event in reversed(events):
        if event["type"] == "user_message":
            return str(event["payload"].get("text") or "")
    return ""


def turn_input(events: list[dict]) -> bytes:
    """The one JSON line written to the adapter's stdin (INTERFACE §2): `{"prompt": …}`."""
    return (json.dumps({"prompt": turn_prompt(events)}, ensure_ascii=False) + "\n").encode("utf-8")


def feed_stdin(stream, data: bytes) -> None:
    """Write the turn input and close; in a thread so an adapter that never reads stdin cannot block us on a full pipe."""
    try:
        stream.write(data)
    except (BrokenPipeError, OSError):
        pass                            # the adapter exited / closed stdin without reading: its business
    finally:
        try:
            stream.close()
        except OSError:
            pass


def read_adapter(inst: Path, script: Path, log: Log, timeout: float) -> dict:
    """Start the adapter and read its stdout **line by line**: events are logged as they come; the last line is the result.

    Line by line rather than waiting for it to finish, so that "being killed midway wastes nothing" — the adapter
    emits as it works and what is done is on disk at once; if it is interrupted halfway (or we kill it on timeout),
    the next run can pick up from there (case c4).

    **cwd = the model's working directory** (the deploy directory, `local/workdir` pointer): set before starting
    so it does not drift with whoever started it (by hand / watch / observer wake). **Every event is checked against
    the contract first**: non-conforming ones are not stored but collected in `bad`, and the tick is judged an error.

    **stdin carries the turn input** (`turn_input`: the wake text), then is closed.

    **Wrapped in a PID namespace** (`namespace_prefix()`): the adapter runs inside, and killing the outer
    `unshare` (SIGKILL) clears it together with the claude it started and claude's grandchildren — ③ only kills this
    one pid, without identifying what is inside. Falls back to a direct start if a namespace cannot be created.
    """
    pid_file = inst / "local" / "adapter.pid"
    result = None
    bad: list[str] = []                 # events that broke the contract and were not logged
    prefix = namespace_prefix()
    env = dict(os.environ)
    if prefix:
        env[IN_NAMESPACE_ENV] = "1"
    # Two readings for the adapter (and everything it starts): whoever starts something that killing the namespace
    # cannot reach (e.g. processes started in a container via `podman --url`) uses them to write a cleanup note
    # `$AAIO_INST/local/<name>.abort` (see run_abort_notes)
    env["AAIO_INST"] = str(inst)
    env["AAIO_SESSION"] = current_session_id(inst)
    with open(inst / "local" / "adapter.err", "ab") as err:
        proc = subprocess.Popen(prefix + [sys.executable, str(script), str(inst)],
                                cwd=str(workdir(inst)), env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=err, start_new_session=True)
        write_atomic(pid_file, str(proc.pid))
        threading.Thread(target=feed_stdin, args=(proc.stdin, turn_input(log.events)), daemon=True).start()
        lines: queue.Queue = queue.Queue()

        def reader() -> None:
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.time() + timeout
        try:
            while True:
                try:
                    line = lines.get(timeout=max(0.1, deadline - time.time()))
                except queue.Empty:
                    kill_tree(proc.pid)
                    raise TurnTimeout(
                        f"the adapter ran past this turn's time limit ({timeout:g} seconds) and was terminated") from None
                if line is None:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    continue            # not our line (e.g. something else printed to stdout); ignore
                if message.get("kind") == "event":
                    problem = check_event(message.get("event"))
                    if problem:
                        bad.append(problem)         # not stored: everything in the database must conform
                    else:
                        event = message["event"]
                        log.append(event["type"], event["payload"])
                elif message.get("kind") == "result":
                    result = message
        finally:
            proc.wait()
            pid_file.unlink(missing_ok=True)
            run_abort_notes(inst)       # killed on timeout / adapter did not finish cleanly: run its cleanup notes now
    if result is None:
        raise RuntimeError("the adapter gave no result")
    if bad:
        return event_contract_failed(result, bad)
    return result


def adapter_step(inst: Path, log: Log) -> str:
    """Call the adapter (④) once and get this turn's work done. Gives "ok" / "busy" / "error".

    **Events are written here**: the adapter emits one event line per step and this stores it on arrival; its temporary
    files are cleaned up after the log is written (log first, then clean up).
    """
    set_status(inst, "request")
    script = inst / ADAPTER_REL

    def fail(payload: dict, timeout: bool = False) -> str:
        """Record an error and also write the reason for the model — it cannot see the error event itself."""
        log.append("error", payload)
        note_error(inst, payload, consecutive_errors(log.events), timeout=timeout)
        return "error"

    if not script.is_file():
        return fail({"class": "permanent",
                     "message": f"the instance has no {ADAPTER_REL} (was it created with recruit?)"})
    try:
        result = read_adapter(inst, script, log, turn_seconds(inst))
    except TurnTimeout as e:
        (inst / "response.part").unlink(missing_ok=True)
        return fail({"class": "transient", "message": str(e)}, timeout=True)
    except RuntimeError as e:
        (inst / "response.part").unlink(missing_ok=True)
        return fail({"class": "transient", "message": str(e)})
    for rel in result.get("cleanup") or []:
        (inst / rel).unlink(missing_ok=True)
    (inst / "response.part").unlink(missing_ok=True)
    if result.get("busy"):
        return "busy"               # the adapter yields by itself (e.g. the session is held by another process); not an error
    if result.get("ok"):
        return "ok"
    return fail(result.get("error") or {"message": "unknown error"})


# ── Rules ────────────────────────────────────────────────────────────

def round_files(wake: dict | None) -> list:
    """The batch of messages one wake is responsible for: what was in the inbox then, plus unfinished ones carried over from the last turn."""
    if not wake:
        return []
    return list(wake["payload"].get("files") or []) + list(wake["payload"].get("unfinished") or [])


def round_cancelled(inst: Path, wake: dict | None, sid: str | None = None) -> bool:
    """Was this turn stopped: the marker left by `ops.py stop` names exactly this wake of the current conversation.

    Voiding is something stop **says explicitly**, not something guessed from the inbox — it used to be recognized by
    "the batch's budget was set to 0", but after the model moved the messages away the inbox also had "no work", so a
    failed turn was taken for a stop and silently dropped.
    """
    if not wake:
        return False
    try:
        data = json.loads((inst / CANCELLED).read_text(encoding="utf-8"))
        if sid is None:
            sid = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("session") == sid and data.get("seq") == wake["seq"]


def names(files: list[str]) -> str:
    shown = ", ".join(files[:WAKE_NAMES_MAX])
    return shown + (f" and {len(files) - WAKE_NAMES_MAX} more" if len(files) > WAKE_NAMES_MAX else "")


def startup_key(inst: Path) -> str:
    """The startup key (full); instances not created by recruit have none."""
    try:
        return (inst / KEY_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def wake_text(inst: Path, d: str, fresh: bool) -> str:
    """Wake message: a new conversation gets the full key once and is asked to read identity; afterwards just "new messages".

    Both carry **this turn's time limit** (`turn_timeout_minutes` from the block, may differ per instance — changing
    facts go here; what a timeout means and what to do about it are in the identity file).
    """
    limit = f"{turn_seconds(inst) / 60:g}"
    key = startup_key(inst)
    if fresh and key:
        return WAKE_TEXT.format(key=key, d=d, limit=limit)
    return WAKE_TEXT_OLD.format(d=d, limit=limit)


def consecutive_errors(events: list[dict]) -> int:
    """How many errors in a row at the end: `decide()` uses it for the backoff step, and notices report the count.

    **Counted across conversations**: after waiting long after an error, the retry tick switches to a new
    conversation (strictly by TTL) and the errors in the old one are no longer visible. So when switching, the number
    of consecutive errors so far is written on the first wake of the new conversation (`carried`), and counting adds it
    back when it reaches that wake — otherwise every switch would restart the backoff and it would never reach "retries
    used up, stop and report the backlog". Only added when errors **directly follow** that wake: a reply in between
    means it did run, so they are not consecutive.
    """
    n = 0
    for event in reversed(events):
        if event["type"] != "error":
            if n and event["type"] == "user_message":
                carried = event["payload"].get("carried")
                if isinstance(carried, int) and not isinstance(carried, bool) and carried > 0:
                    n += carried
            break
        n += 1
    return n


def decide(inst: Path, events: list[dict]) -> tuple:
    """Decide the next step when idle (or failed) → ("wake", attempt, carried-over files) / ("resend",) / (state, reason for stopping).

    **Whether a turn finished is read from the log, not the inbox**. The inbox only answers "are there unread
    messages" — the model moves messages out once read and then works on them; not being in the inbox does not mean done.

    · The turn ended with an error = not finished, regardless of the inbox:
        stopped (`ops.py stop` left a marker)   → idle, the turn is void;
        error retrying cannot fix (`permanent`) → stop and report at once;
        other errors                            → resend the same request per RETRY_MINUTES; stop and report when used up.
    · The turn ended normally: files of this batch still in the inbox = not fully read; wake again per the same table, stop when used up.
    · New files outside this batch appear in the inbox: wake at once unless failing; if already stalled, a new batch, counted afresh.
    """
    inbox = wake_files(inst)
    wake = last_wake(events)
    batch = wake["payload"]["files"] if wake else []
    new = [f for f in inbox if f not in batch]
    left = [f for f in batch if f in inbox]
    last = events[-1] if events else None
    now = time.time()

    if last and last["type"] == "error":
        if round_cancelled(inst, wake):
            # A stopped turn: its error is not resent. But **new messages outside this batch** form a new batch and wake
            # it as usual (same rule as the stalled branch below) — otherwise after stop only "idle" remains and new
            # messages cannot wake it, while cancelled is only removed "when writing the next wake" (run()): each waits
            # for the other = deadlock.
            return ("wake", 0, []) if new else ("idle", None)
        fails = consecutive_errors(events)
        message = last["payload"].get("message", "")
        hopeless = last["payload"].get("class") in NO_RETRY_CLASSES
        if hopeless or fails > len(RETRY_MINUTES):
            if new:
                return "wake", 0, []
            if hopeless:
                return "stalled", f"hit an error retrying cannot fix; not retried. {message}"
            return "stalled", f"{fails} errors in a row; stopped retrying. Last one: {message}"
        if now < last["ts"] + RETRY_MINUTES[fails - 1] * RETRY_UNIT_SECONDS:
            return "backoff", None
        return ("resend",)

    if not inbox:
        return "idle", None
    if not wake or not left:
        return "wake", 0, []
    attempt = wake["payload"].get("attempt", 0)
    if attempt >= len(RETRY_MINUTES):
        if new:
            return "wake", 0, []
        return "stalled", f"woken {attempt + 1} times; these messages stayed in the inbox."
    if new or now >= last["ts"] + RETRY_MINUTES[attempt] * RETRY_UNIT_SECONDS:
        return "wake", attempt + 1, left
    return "backoff", None


# ── Auto-archiving read messages ──────────────────────────────

def archive_read(inst: Path, events: list[dict]) -> list[str]:
    """After a normal finish, move files that have read evidence and are still the same version; ones without evidence are reminded again."""
    paths = visible_files(inst / "inbox")
    versions = read_versions(paths, events)
    # The delivery thread may append to ERROR.md; the final version check and the move happen under one lock.
    with ERROR_LOCK:
        return [p.name for p in paths if p.name in versions
                and still_version(p, versions[p.name]) and move_to_read(inst, p)]


# ── One tick ─────────────────────────────────────────────────────────

def settle_state(inst: Path, verdict: tuple) -> str:
    """The states that do not call the adapter: write/remove STALLED.md, report a backlog upward. Returns the state name."""
    state, why = verdict
    stalled = inst / "STALLED.md"
    if state == "stalled":
        inbox = [p.name for p in visible_files(inst / "inbox")]
        write_if_changed(stalled, STALLED_TEXT.format(why=why, names=names(inbox) or "(none)",
                                                      d=INSTANCE_DIR))
        report_backlog(inst, why)       # report upward once
    elif state == "idle":
        stalled.unlink(missing_ok=True)
        (inst / BACKLOG_MARKER).unlink(missing_ok=True)
    return state


def call_adapter(inst: Path, log: Log) -> str:
    """Call the adapter once and wait for the turn to finish; mark "running" before and clear it after.

    If ③ is SIGKILLed (or killed on timeout) the mark stays on disk; the next heartbeat sees it, knows "the last tick
    did not finish" and calls again — **how far it got and what is left is for the adapter to read from the log**.
    """
    write_atomic(inst / INFLIGHT, f"{os.getpid()}\n")
    pump = OutboxPump(inst)                 # live outbox delivery during the turn
    pump.start()
    try:
        return adapter_step(inst, log)
    finally:
        pump.stop()
        (inst / INFLIGHT).unlink(missing_ok=True)


def pending_adapter_switch(inst: Path) -> dict | None:
    try:
        ticket = json.loads((inst / SWITCH_MARKER).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(ticket, dict) or not ticket.get("id") or not isinstance(ticket.get("session"), str):
        raise ValueError(f"{SWITCH_MARKER} is corrupt; cannot continue the switch safely")
    return ticket


def switch_previous_wake(inst: Path, log: Log, old_sid: str) -> dict | None:
    """Only wakes that were interrupted or failed need continuing across adapters; a stop is not an error to retry."""
    events = log.events if old_sid == log.sid else (log.read_events(old_sid) if old_sid else [])
    last = next((e for e in reversed(events) if not is_retired(e)), None)
    if (inst / INFLIGHT).exists() or (last and last["type"] == "error"):
        wake = last_wake(events)
        if wake and not round_cancelled(inst, wake, old_sid):
            return wake
    return None


@dataclass
class TurnPlan:
    """Decision for one tick: either settle without invoking the adapter, or invoke it with an optional new wake."""
    action: str                                       # "settle" | "call"
    verdict: tuple = ("idle", None)                   # used when action == "settle"
    backoff: dict | None = None                       # attempt + next_at when verdict[0] == "backoff"
    wake: int | None = None                           # wake attempt number; None = resend without writing a new wake
    carried: int = 0                                  # errors in a row carried across a TTL/fresh rollover
    unfinished: list = field(default_factory=list)
    still: list = field(default_factory=list)         # re-wake: last batch files not yet recognized as read
    chat_again: str = ""
    already_sent: set = field(default_factory=set)
    ticket: dict | None = None                        # pending adapter/config switch ticket
    switched_wake: dict | None = None


def plan_turn(inst: Path, log: Log, chat: bool | None = None) -> TurnPlan:
    """Decide what this tick should do from the inbox, log, inflight mark, fresh/TTL state, and switch ticket.

    Separates the 4 wake/recovery modes (adapter switch handover, crashed switch resume, normal decide, resend/inflight
    with optional TTL/fresh rollover) from lock acquisition, subprocess execution, and outbox delivery.
    """
    chat = is_chatbot(inst) if chat is None else chat
    ticket = pending_adapter_switch(inst)
    current_wake = last_wake(log.events)
    switched_wake = (current_wake if ticket and current_wake
                     and current_wake["payload"].get("harness_switch") == ticket["id"] else None)

    if ticket and not switched_wake:
        previous_wake = switch_previous_wake(inst, log, ticket["session"])
        if not previous_wake and not wake_files(inst):
            return TurnPlan("settle", ("idle", None))  # only schedule the switch when there is work; idle does not call the model
        unfinished = [f for f in round_files(previous_wake) if not (inst / "inbox" / f).exists()]
        chat_again = previous_wake["payload"].get("text", "") if (chat and previous_wake) else ""
        already_sent = set(round_files(previous_wake)) if chat_again else set()
        return TurnPlan("call", wake=0, unfinished=unfinished, chat_again=chat_again,
                        already_sent=already_sent, ticket=ticket)

    if switched_wake:
        return TurnPlan("call", wake=None, ticket=ticket, switched_wake=switched_wake)

    if not (inst / INFLIGHT).exists():
        verdict = decide(inst, log.events)
        if verdict[0] == "wake":
            return TurnPlan("call", wake=verdict[1], still=list(verdict[2]))
        if verdict[0] != "resend":
            return TurnPlan("settle", verdict,
                            backoff=backoff_info(log.events) if verdict[0] == "backoff" else None)

    # Resend or crashed INFLIGHT: keep the same wake unless TTL/FRESH says it is time to switch conversations.
    if log.events and (log.expired() or (inst / FRESH).exists()):
        prev = last_wake(log.events)
        chat_again = (prev or {}).get("payload", {}).get("text", "") if chat else ""
        unfinished = [f for f in round_files(prev) if not (inst / "inbox" / f).exists()]
        return TurnPlan("call", wake=0, carried=consecutive_errors(log.events),
                        unfinished=unfinished, chat_again=chat_again)

    return TurnPlan("call", wake=None)


def write_wake(inst: Path, log: Log, plan: TurnPlan, chat: bool) -> None:
    """Switch conversations if due, build and store the wake `user_message`, and archive chatbot inputs."""
    if log.events and (plan.ticket or log.expired() or (inst / FRESH).exists()):
        log.switch("adapter or config switched" if plan.ticket else "")
    (inst / FRESH).unlink(missing_ok=True)
    inbox = wake_files(inst)
    sending = chat_files(inst) if chat else []
    if chat:                        # chatbot: the original messages joined into one as the wake; no key, limit or system words
        text = chat_text([p for p in sending if p.name not in plan.already_sent])
        if plan.chat_again:
            text = plan.chat_again + ("\n\n" + text if text else "")
        inbox = [p.name for p in sending]
    else:
        # The first message in this conversation = a new conversation: give the full key once and ask it to read identity first
        text = wake_text(inst, INSTANCE_DIR, fresh=not log.events)
        if plan.unfinished:
            text += " " + WAKE_UNFINISHED.format(names=names(plan.unfinished), d=INSTANCE_DIR)
        still = [f for f in plan.still if f in inbox]
        if still:
            text += " " + WAKE_STILL.format(names=names(still))
    (inst / "STALLED.md").unlink(missing_ok=True)
    payload = {"text": text, "files": inbox, "attempt": plan.wake}
    if plan.unfinished:
        payload["unfinished"] = plan.unfinished      # the unfinished batch carried over from the last turn (see round_files)
    if plan.carried:
        payload["carried"] = plan.carried            # errors in a row before switching conversations (see consecutive_errors)
    if plan.ticket:
        payload["harness_switch"] = plan.ticket["id"]  # crashed after writing the wake: recognize it, do not write another
    log.append("user_message", payload)
    (inst / CANCELLED).unlink(missing_ok=True)   # forget the last turn's stop marker only after the new wake is stored
    for path in sending:            # chatbot: sent counts as read — log first, then move (killed in between only resends, never loses)
        move_to_read(inst, path)


def _run(inst: Path) -> tuple[str, dict | None]:
    """Run one tick and return `(state, backoff_info_or_None)` so `main()` settles status without module-level globals."""
    for d in ("inbox/read", "outbox", "sent", "running", "blobs"):
        (inst / d).mkdir(parents=True, exist_ok=True)
    kill_orphans(inst)
    (inst / "response.part").unlink(missing_ok=True)
    log = Log(inst)

    reconcile(inst)                        # account for delivered letters first (including hand-dropped ones and job receipts)
    deliver_outbox(inst)                    # deliver whatever has piled up in outbox first

    chat = is_chatbot(inst)
    plan = plan_turn(inst, log, chat=chat)
    if plan.action == "settle":
        return settle_state(inst, plan.verdict), plan.backoff

    if read_hold(inst):                     # the adapter says it cannot run now (e.g. usage limit): do not call before then
        return "hold", None
    lock = take_lock(inst)                  # take the concurrency lock first, then touch the books
    if lock is None:
        return "busy", None                 # no slot: log / budget / conversation untouched; the next heartbeat comes back unchanged
    try:
        if plan.wake is not None:
            write_wake(inst, log, plan, chat)
        if plan.ticket:
            if plan.switched_wake:         # crashed between storing the wake and starting: finish up, then continue with the same wake
                (inst / CANCELLED).unlink(missing_ok=True)
                if chat:
                    sent = set(plan.switched_wake["payload"]["files"])
                    for path in chat_files(inst):
                        if path.name in sent:
                            move_to_read(inst, path)
            write_atomic(inst / INFLIGHT, f"{os.getpid()}\n")
            (inst / SWITCH_MARKER).unlink()
        outcome = call_adapter(inst, log)   # call once, wait for it to finish
        if outcome == "ok" and not chat:    # failed turns are left alone and resent as usual
            archive_read(inst, log.events)
        # **Before releasing the lock**, change the state from "running" (main writes the same again when finishing): the
        # roster checks "is what says running really running" by whether it holds a concurrency lock; the delivery
        # below holds no lock, so it must not still say running.
        settle_status(inst, outcome if outcome in ("ok", "busy") else "error")
    finally:
        lock.release()                      # release the lock as soon as the adapter stops; delivery takes no slot
    deliver_outbox(inst)                    # deliver the outbox messages it wrote this turn

    if outcome == "busy":                   # the adapter yielded (the wake is already recorded; comes back per the backoff table)
        return "busy", None
    if outcome != "ok":
        return "error", None                # no immediate retry here; the next heartbeat comes back per backoff
    return "ok", None


def run(inst: Path) -> str:
    """This tick: decide whether to wake the adapter; if so, wake it once, wait for it, deliver the outbox, and exit.

    ③ is the runtime between "messaging ↔ adapter": it decides whether to call the adapter this tick only from **the
    inbox and the log** (the structural books); once called it waits for the adapter to finish (**how far it gets and
    which tools it uses is the adapter's business**), records the events it emits, then delivers outbox
    messages. One run calls the adapter at most once — unfinished retries stay on the books for the next heartbeat.
    """
    return _run(inst)[0]


USAGE = "run.py <instance dir>"


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    if len(argv) != 1 or argv[0].startswith("-"):
        print(f"usage: {USAGE}", file=sys.stderr)
        return 2
    inst = Path(argv[0]).resolve()
    if not (inst / "IDENTITY.md").is_file():
        print(f"not an instance directory (no IDENTITY.md): {inst}", file=sys.stderr)
        return 2
    (inst / "local").mkdir(exist_ok=True)
    (inst / "inbox").mkdir(exist_ok=True)
    lock = open(inst / "local" / "lock", "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0                    # a run for this instance is already in progress
    try:
        write_atomic(inst / RUN_PID, f"{os.getpid()}\n")    # record myself: stop uses it to interrupt this turn
        state, backoff = _run(inst)
        settle_status(inst, state, backoff=backoff)
        return 0
    except Exception:
        report_error(inst, "# Runtime error\n\n```\n" + traceback.format_exc() + "```\n")
        set_status(inst, "crashed")
        raise
    finally:
        (inst / RUN_PID).unlink(missing_ok=True)
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
