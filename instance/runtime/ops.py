#!/usr/bin/env python3
"""ops.py stop|fresh|logs [name] | attention [note] | push <file> [note] | scan on|off — operations on an instance,
see what it did recently, ask the user to take a look, push a file for the user to see, turn waking
for your own group on or off (managers).

    ./.aaio/ops.py stop          # interrupt the turn "I" am running (= Ctrl+C in a conversation)
    ./.aaio/ops.py stop w1       # interrupt w1's, in the same group
    ./.aaio/ops.py fresh         # make "me" start a new conversation at the next wake
    ./.aaio/ops.py fresh w1
    ./.aaio/ops.py logs w1       # last 3 turns of w1's current conversation: text as is, wakes / thinking / tools folded to one line each
    ./.aaio/ops.py logs w1 -n 10 # last 10 turns
    ./.aaio/ops.py logs w1 --raw # fold nothing: wake text, thinking, tool inputs and results all as is
    ./.aaio/ops.py attention the dataset path needs your confirmation   # ask the user to look at "me" (I get marked in the UI)
    ./.aaio/ops.py push out/loss.png loss curve of round 3             # push a file for the user to see (the "Files" panel in the UI)
    ./.aaio/ops.py scan on       # (managers) let watch wake the workers in my group; `off` stops waking them

No name means **yourself**; a name is looked up in **this group** (same rule as `roster.py`: the manager and its workers).
`--json` gives machine-readable output.

**stop** (interrupt a turn):
  1. Kill the processes of this turn. **First ③ (`run.pid`), then ④ (`adapter.pid`)** — ③ is the only writer of the log
     and `inbox/ERROR.md`; with it gone first, it never sees the EOF after ④ is killed and never records "interrupted" as
     an `error` (that error would make the next tick back off and resend the turn). ④'s pid is **the `unshare` wrapping the
     adapter** (the PID namespace wrapper, see `namespace_prefix` in `runtime/run.py`) — killing that one makes the kernel
     take every process in the namespace with it (the adapter, the claude it started, claude's grandchildren in their own session);
  2. Delete `local/inflight` (otherwise the next tick skips the decision and calls again), and leave a `local/cancelled`:
     **this turn is void** (records which wake of which conversation). ③ honors this marker — if the turn left an
     error, it is not resent; ③ does not guess from the inbox whether the turn was stopped;
  3. Set `budget:` of **the current batch** of inbox messages to 0 — the next tick's `wake_files` excludes them, so `idle`,
     no automatic restart. The messages **stay where they are** (not moved) and the model sees them when another message
     wakes it; so a line `stopped: <time>` is added too (at the **end** of the header; no other header line moves) —
     `budget: 0` alone cannot tell "stopped" from "note, do not wake", and with this line the model knows the task was stopped;
  4. Also set `budget:` of every message in its `outbox/` that **has not been sent yet** (including scheduled ones, `after:`) to 0
     — still delivered, but without waking the recipient; otherwise it would soon be woken by its own scheduled message;
  5. Write `local/status.json` = `stopped` once (record the real state at the end, otherwise it stays at `request`, see P5).
  Not an error, no backoff: ③ was interrupted, it did not fail.

  **When run inside an instance (the model runs it itself), none of the above is done by this process**: the instance
  is in a PID namespace and cannot see or signal outside processes. Instead it passes "please stop it" to `watch.fifo` in the
  global directory; watch runs that instance's `ops.py stop` outside and this waits for its receipt in `local/stop.reply`.
  If watch is not running it cannot stop anything (reported, exit 1) — the user stopped watch; ask the user.

**fresh**: writes a marker; ③ switches to a new conversation **at the next wake** (a running turn is not affected).

**logs** (read-only, anyone may use it): reads the log of the instance's **current conversation**, starting from the Nth latest
wake. One turn = from one wake until the next. By default only the model's **text** is shown as is; everything else (wakes,
thinking, tool calls and results) is folded into summary lines — not needed to see "what it said lately"; use `--raw` for
them. The first line has the conversation id, last activity and context reading (same number as `roster.py`). **The full
startup key in wake text is always blanked** (also with `--raw` / `--json`).

**attention** (only for yourself): leaves a small file under `attention/` in the **global directory** (one per instance; asking
again overwrites it); the observer reads it and marks the instance in the tree; when the user opens its conversation the
observer deletes the file. **None of the instance's own files are touched**, nobody is woken and the turn is not interrupted —
it only makes the instance visible to the user. The note keeps one line only.

**push**: **copies** a file into `files/<id>/` in the global directory (with a `meta.json` next to it: who pushed it, when,
original name, size, a one-line note); it shows up in the observer's "Files" panel to open, download or delete. The copy is a
snapshot of this moment — later edits to the original do not change what the user sees. At most 20 MB per file; no directories.

**scan** (only for yourself, managers only): sets the `scan` switch at the top of **your own** `registry.toml` (the table of
your group). Off (the default for a new group): watch does not wake the instances listed in it. Same lock and atomic write
as every other registry change; nothing else in the table is touched. The observer has the same switch on each manager row.
"""
import base64
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent          # my own `.aaio/`
sys.path.insert(0, str(HERE))
import roster  # noqa: E402  (name resolution and finding "this group"'s table, same rules as roster)

RUN_PID = Path("local") / "run.pid"
INFLIGHT = Path("local") / "inflight"
CANCELLED = Path("local") / "cancelled"     # "the current turn is void": written by stop, read by ③
HOLD = Path("local") / "hold"               # adapter note "do not call me before T": cleared when stop resets to idle
FRESH = Path("local") / "fresh"
SESSION_POINTER = Path("local") / "session"
DB = Path("local") / "events.db"
INBOX = "inbox"
OUTBOX = "outbox"
KEY_IN_TEXT = re.compile(r"key:[0-9A-Za-z_-]+")   # the full startup key in wake text (only in the first wake of a new conversation)
KEY_MASKED = "key:(hidden)"
ATTENTION_DIR = "attention"     # in the global directory: markers left by `ops.py attention` (read by the observer, deleted when the user opens it)
ATTENTION_TEXT_MAX = 200        # at most this many characters of the note are kept
FILES_DIR = "files"             # in the global directory: files pushed to the user by `ops.py push`, one subdirectory per file
FILE_DATA = "data"              # the file's content in that subdirectory (fixed name: the original name is in meta and never used as a path)
FILE_META = "meta.json"
PUSH_MAX_BYTES = 20 * 1024 * 1024   # limit per file (must be downloadable remotely / on a phone)
PUSH_NOTE_MAX = 200
LOGS_ROUNDS = 3                 # turns shown by `logs` without `-n`
STOP_WAIT = 8.0                 # how long to wait for ③ to clean up before SIGKILL
IN_NAMESPACE_ENV = "AAIO_IN_NAMESPACE"  # marker ③ sets for processes in the namespace: present = I cannot see outside processes
HOME_POINTER = Path("local") / "home"
WATCH_FIFO = "watch.fifo"       # the pipe watch listens on in the global directory: inside a namespace, ask it to stop
STOP_REPLY = Path("local") / "stop.reply"   # receipt watch leaves in that instance when done
RELAY_WAIT = 30.0               # seconds to wait for the receipt (killing a tree takes watch a few seconds at most)
NO_WATCH_TEXT = "watch is not running, so nothing can be stopped. watch belongs to the user: use `ops.py attention` if needed."
NO_REPLY_TEXT = "Asked watch to stop it; no answer for {seconds:g} seconds. Run `roster.py` to see whether it stopped."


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


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_pid(path: Path):
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def is_ours(pid, inst: Path) -> bool:
    """Is this pid still a process of this instance (same test as ③'s kill_orphans)."""
    try:
        cmdline = proc_cmdline(pid)
    except (OSError, TypeError, ValueError):
        return False
    return str(inst) in cmdline


def kill_tree(pid: int) -> None:
    """SIGTERM first (gives it a chance to clean up), then SIGKILL the **process group**; **do not give up just because the leader exited first**.

    Same rule as ③'s `runtime/run.py`. Two reasons: when the adapter runs in a PID namespace, this pid is the outer
    `unshare`, and only the SIGKILL takes the whole tree inside with it; the SIGKILL to `run.pid`'s group is needed too —
    this used to `return` once the leader was gone, which is exactly why claude stayed behind.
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


# ── Name → instance directory ────────────────────────────────────────

def resolve(name) -> Path:
    """No name = yourself; otherwise look it up in "this group" (manager / workers / yourself)."""
    table = roster.my_table()
    if not table.is_file():
        sys.exit(f"cannot read the table you belong to: {table} (is the `local/manager` pointer broken?)")
    head = roster.group_head(table)
    if not name or name == roster.name_of(HERE):
        return HERE
    if name == roster.name_of(head):
        return head
    for entry in roster.read_entries(table):
        if str(entry.get("name")) == name:
            return Path(str(entry["path"]))
    sys.exit(f"this group has no instance named {name} (run `./.aaio/roster.py` to see who is there)")


# ── stop ─────────────────────────────────────────────────────────────

def current_round(inst: Path) -> tuple:
    """The current turn → `(conversation id, seq of that wake, the batch's file names)`; `("", None, [])` if none.

    "This turn" = the last user_message with `files` in the log (same rule as ③'s `last_wake`).
    """
    nothing = ("", None, [])
    try:
        sid = (inst / SESSION_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return nothing
    db = inst / DB
    if not sid or not db.is_file():
        return nothing
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return nothing
    try:
        rows = conn.execute("SELECT seq, payload FROM events WHERE session_id=? AND type='user_message'"
                            " ORDER BY seq DESC", (sid,)).fetchall()
        for seq, blob in rows:
            try:
                payload = json.loads(gzip.decompress(blob))
                if payload.get("_blob_ref"):
                    full = conn.execute("SELECT blob FROM event_blobs WHERE session_id=? AND seq=?",
                                        (sid, seq)).fetchone()
                    if full:
                        payload = json.loads(gzip.decompress(full[0]))
            except (OSError, ValueError, sqlite3.Error):
                continue
            if "files" in payload:
                return sid, seq, list(payload.get("files") or [])
    except sqlite3.Error:
        return nothing
    finally:
        conn.close()
    return nothing


def current_batch(inst: Path) -> list:
    """File names of the current turn's batch."""
    return current_round(inst)[2]


def cancel_round(inst: Path) -> bool:
    """Leave a marker: the current turn is **void**. When ③ sees it, the error this turn left is not resent.

    The marker records which wake of which conversation, so it only covers this turn; ③ deletes it when the next turn starts.
    It is the explicit record of "stopped" — ③ no longer guesses from "the inbox batch has budget 0".
    """
    sid, seq, _files = current_round(inst)
    if seq is None:
        return False
    write_atomic(inst / CANCELLED, json.dumps({"session": sid, "seq": seq}) + "\n")
    return True


HEAD_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*:(\s|$)")     # one header line: `key: value`


def head_size(lines: list) -> int:
    """Number of header lines: the consecutive `key: value` lines at the start of the file (same rule as `deliver.py`)."""
    n = 0
    while n < len(lines) and HEAD_FIELD.match(lines[n]):
        n += 1
    return n


def set_budget(path: Path, value: int) -> bool:
    """Set the header's budget to value (insert one after `to:` if absent); returns True if changed."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    lines = text.splitlines()
    tail = "\n" if text.endswith("\n") else ""
    size = head_size(lines)
    for i, line in enumerate(lines[:size]):
        if re.match(r"^budget:\s*\S+\s*$", line):
            if line.strip() == f"budget: {value}":
                return False
            lines[i] = f"budget: {value}"
            path.write_text("\n".join(lines) + tail, encoding="utf-8")
            return True
    for i, line in enumerate(lines[:size]):
        if re.match(r"^to:\s*\S+\s*$", line):
            lines.insert(i + 1, f"budget: {value}")
            path.write_text("\n".join(lines) + tail, encoding="utf-8")
            return True
    # Neither budget: nor to: (a bare message): insert at the very top (deliver.py's fallback)
    path.write_text(f"budget: {value}\n" + text, encoding="utf-8")
    return True


STOPPED_KEY = "stopped"                                         # marker of a stopped task


def mark_stopped(path: Path) -> bool:
    """Add a line `stopped: <time>` at the **end** of the header; leave it if already there. Returns True if added.

    At the end (before the blank line between header and body) so that **no existing header line moves**: `to:` / `budget:` /
    `from:` / `type:` / `re:` stay on their lines, and parsers that only read the first lines are unaffected. The header =
    the consecutive `key: value` lines at the start of the file (`set_budget` has just ensured at least one `budget:` line).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    lines = text.splitlines()
    tail = "\n" if text.endswith("\n") else ""
    end = 0
    while end < len(lines) and HEAD_FIELD.match(lines[end]):
        if lines[end].startswith(f"{STOPPED_KEY}:"):
            return False
        end += 1
    if end == 0:                                # no header (should not happen): do not force one in and damage the body
        return False
    lines.insert(end, f"{STOPPED_KEY}: {time.strftime('%Y-%m-%d %H:%M', time.localtime())}")
    path.write_text("\n".join(lines) + tail, encoding="utf-8")
    return True


def zero_batch(inst: Path) -> int:
    """Set budget of the current inbox batch to 0 and mark it `stopped:`; returns how many were changed."""
    n = 0
    for name in current_batch(inst):
        path = inst / INBOX / name
        if not path.is_file():
            continue
        changed = set_budget(path, 0)
        if mark_stopped(path) or changed:
            n += 1
    return n


def zero_pending(inst: Path) -> int:
    """Also set messages in the inbox **outside this batch** that would still wake it to `budget: 0`; returns how many.

    _(user)_ "stop means I want it to stop; messages already in the inbox should not wake it." Messages queued before the stop
    (sent by others while it was on hold, arrived while it waited for a lock) are not "new messages" — only ones arriving
    **after** the stop wake it. They were never started, so only the budget changes and **no `stopped:`** is added (that marker
    means "interrupted halfway, ask whoever assigned it first"). The files stay in the inbox and the model sees them when a
    new message wakes it. `ERROR.md` is handled by `mute_error_note`.
    """
    batch = set(current_batch(inst))
    try:
        files = sorted(p for p in (inst / INBOX).iterdir()
                       if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp")
                       and p.name not in batch and p.name != ERROR_NOTE)
    except OSError:
        return 0
    return sum(1 for path in files if set_budget(path, 0))


def zero_outbox(inst: Path) -> int:
    """Set `budget:` of every message in outbox that has not been sent yet to 0; returns how many.

    A stopped instance should not use its own outgoing messages to wake others (or itself later — scheduled delivery with
    `after:`): the messages are still delivered, just without waking. Delivery honors the message's own `budget`, so changing this line is enough.
    """
    try:
        files = sorted(p for p in (inst / OUTBOX).iterdir()
                       if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp"))
    except OSError:
        return 0
    return sum(1 for path in files if set_budget(path, 0))


ERROR_NOTE = "ERROR.md"         # the error / delivery failure note ③ writes for the model in the inbox


def mute_error_note(inst: Path) -> bool:
    """Set `inbox/ERROR.md` to `budget: 0`; returns True if changed.

    ③ writes it about **this instance's own** turns. Delivery failure notes do wake (the model must fix outbox), and it was
    most likely written during the stopped turn and is not in "the current batch" — unmuted, it would wake the instance on
    the next tick after stop, and if not handled, again and again per the backoff table. Muted, the file stays in the inbox
    and the model still sees it when a new message wakes it.
    """
    path = inst / INBOX / ERROR_NOTE
    return path.is_file() and set_budget(path, 0)


def write_status(inst: Path, state: str) -> None:
    """Write `local/status.json` once (same shape as ③'s `set_status`)."""
    now = round(time.time(), 3)             # stop is a state change: since counts from now
    write_atomic(inst / "local" / "status.json",
                 json.dumps({"state": state, "ts": now, "since": now}, ensure_ascii=False))


def relay_stop(inst: Path) -> dict:
    """Ask watch to stop it (we are inside a namespace): pass a line through the pipe and wait for its receipt. Returns the same table as `ops.py stop --json`.

    Returns a table (`ok: False` + `error`) on failure too, never raises. If stopping yourself, the receipt never comes — as
    soon as watch acts, this process disappears with the whole namespace, which is exactly the intended result.
    """
    home = roster.read_pointer(inst / HOME_POINTER) or roster.read_pointer(HERE / HOME_POINTER)
    token = os.urandom(8).hex()
    reply = inst / STOP_REPLY
    try:
        reply.unlink(missing_ok=True)       # a receipt from last time that nobody collected
        if home is None or not roster.fifo_listened(home / WATCH_FIFO):
            return {"ok": False, "instance": str(inst), "error": NO_WATCH_TEXT}
        fd = os.open(home / WATCH_FIFO, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, f"stop\t{inst}\t{token}\n".encode("utf-8"))     # one line, far below PIPE_BUF: written atomically
        finally:
            os.close(fd)
    except OSError:
        return {"ok": False, "instance": str(inst), "error": NO_WATCH_TEXT}
    deadline = time.time() + RELAY_WAIT
    while time.time() < deadline:
        try:
            data = json.loads(reply.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data.get("token") == token:
            reply.unlink(missing_ok=True)
            data.pop("token", None)
            return data
        time.sleep(0.2)
    return {"ok": False, "instance": str(inst), "error": NO_REPLY_TEXT.format(seconds=RELAY_WAIT)}


def report_stop(result: dict, as_json: bool) -> dict:
    if as_json:                 # one JSON line only: when watch stops on our behalf it reads the **last line**
        print(json.dumps(result, ensure_ascii=False))
        return result
    if not result.get("ok"):
        print(result.get("error") or "not stopped.", file=sys.stderr)
    elif result.get("killed"):
        changed = result.get("budget_zeroed")
        print(f"Interrupted this turn (killed {result['killed']} processes)"
              + (f" and set budget of {changed} messages to 0" if changed else "") + ".")
    else:
        print("Not running.")
    if result.get("ok") and result.get("pending_zeroed"):
        print(f"The other {result['pending_zeroed']} messages queued in the inbox were also set to budget 0 (kept, will not wake; only messages arriving after stop wake it).")
    if result.get("ok") and result.get("outbox_zeroed"):
        print(f"The {result['outbox_zeroed']} unsent messages in outbox were also set to budget 0 (still delivered, will not wake).")
    if result.get("ok") and result.get("error_note_muted"):
        print("inbox/ERROR.md was also set to budget 0 (kept for the model, will not wake it again).")
    if result.get("ok") and result.get("hold_cleared"):
        print("The local hold note was cleared too: no more waiting for the reset time; a message can wake it.")
    return result


ABORT_TIMEOUT = 30


def run_abort_notes(inst: Path) -> list:
    """Run the cleanup notes `local/*.abort` left by the adapter (`{"argv": [...], "env": {...}}`), deleting each after running.
    Same rule as the function of the same name in the runtime's `run.py`; failures are only logged to `local/abort.err`."""
    done = []
    for note in sorted((inst / "local").glob("*.abort")):
        try:
            data = json.loads(note.read_text(encoding="utf-8"))
            argv = [str(a) for a in data["argv"]]
            extra = {str(k): str(v) for k, v in (data.get("env") or {}).items()}
        except (OSError, ValueError, KeyError, TypeError):
            argv, extra = [], {}
        note.unlink(missing_ok=True)
        if not argv:
            continue
        env = {k: v for k, v in os.environ.items() if k != IN_NAMESPACE_ENV}
        env.update(extra)
        try:
            with open(inst / "local" / "abort.err", "ab") as err:
                err.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {note.name}: {argv}\n".encode("utf-8"))
                err.flush()
                subprocess.run(argv, cwd=str(inst), env=env, stdin=subprocess.DEVNULL,
                               stdout=err, stderr=err, timeout=ABORT_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            with open(inst / "local" / "abort.err", "ab") as err:
                err.write(f"  failed: {type(e).__name__}: {e}\n".encode("utf-8"))
        done.append(note.name)
    return done


def do_stop(inst: Path, as_json: bool = False) -> dict:
    if os.environ.get(IN_NAMESPACE_ENV):
        return report_stop(relay_stop(inst), as_json)
    targets = []
    for pid_file in sorted((inst / "local").glob("*.pid")):
        pid = read_pid(pid_file)
        if pid and is_ours(pid, inst):
            targets.append((pid_file.name, pid))
    # **Kill ③ (run.pid) first**: it is the only writer of the log and inbox/ERROR.md. With it gone first it never sees the EOF
    # after ④ is killed and never records "interrupted" as an error — that error would make the next tick back off and resend the turn.
    targets.sort(key=lambda t: t[0] != RUN_PID.name)
    for _, pid in targets:
        kill_tree(pid)
    aborted = run_abort_notes(inst)     # cleanup notes left by the adapter (e.g. processes in a container)
    (inst / INFLIGHT).unlink(missing_ok=True)
    cancel_round(inst)
    # One click back to idle: the adapter's "do not call me before T" is cleared too — the user decides, no waiting for the limit reset.
    # The "error" half is covered by `cancelled` (decide returns idle when it sees it; this turn's error is not resent); hold is a separate
    # path in run() unrelated to the log — if stop left it, the instance would stay "on hold" and new messages could not wake it.
    held = (inst / HOLD).exists()
    (inst / HOLD).unlink(missing_ok=True)
    changed = zero_batch(inst)
    pending = zero_pending(inst)
    muted = zero_outbox(inst)
    error_muted = mute_error_note(inst)
    # Record the real state at the end (P5): interrupted a turn → stopped; not running (backing off / on hold / stalled) → idle directly —
    # everything that would wake it has been cleared above, no need to wait for ③'s next tick to fix it.
    write_status(inst, "stopped" if targets else "idle")
    return report_stop({"ok": True, "instance": str(inst), "killed": len(targets),
                        "budget_zeroed": changed, "pending_zeroed": pending, "outbox_zeroed": muted,
                        "error_note_muted": error_muted, "hold_cleared": held,
                        "aborted": aborted}, as_json)


# ── fresh ────────────────────────────────────────────────────────────

def do_fresh(inst: Path, as_json: bool = False) -> dict:
    (inst / "local").mkdir(parents=True, exist_ok=True)
    write_atomic(inst / FRESH, "1\n")
    result = {"ok": True, "instance": str(inst), "fresh": True}
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("Noted: the next wake starts a new conversation.")
    return result


# ── logs ─────────────────────────────────────────────────────────────

def read_tail(inst: Path, rounds: int) -> tuple:
    """`(current conversation id, events of the last `rounds` turns)`: from the `rounds`th latest wake on, in order.

    Read backwards and stop once enough wakes are counted — however long the conversation, only the needed part is decoded.
    Oversized event bodies live in `event_blobs` (same rule as ③'s `decode`).
    """
    try:
        sid = (inst / SESSION_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return "", []
    db = inst / DB
    if not sid or not db.is_file():
        return sid, []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return sid, []
    out, wakes = [], 0
    try:
        cursor = conn.execute("SELECT seq, ts, type, payload FROM events WHERE session_id=?"
                              " ORDER BY seq DESC", (sid,))
        for seq, ts, type_, blob in cursor.fetchall():
            try:
                payload = json.loads(gzip.decompress(blob))
                if payload.get("_blob_ref"):
                    row = conn.execute("SELECT blob FROM event_blobs WHERE session_id=? AND seq=?",
                                       (sid, seq)).fetchone()
                    if row:
                        payload = json.loads(gzip.decompress(row[0]))
            except (OSError, ValueError, AttributeError):
                payload = {"_broken": True}
            if type_ == "user_message" and isinstance(payload.get("text"), str):
                # The full startup key is only for the instance itself to see in its wake: always blanked when showing logs, also with `--raw` / `--json`
                payload["text"] = KEY_IN_TEXT.sub(KEY_MASKED, payload["text"])
            out.append({"seq": seq, "ts": ts, "type": type_, "payload": payload})
            if type_ == "user_message" and "files" in payload:
                wakes += 1
                if wakes >= rounds:
                    break
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    out.reverse()
    return sid, out


def stamp(ts) -> str:
    return time.strftime("[%m-%d %H:%M]", time.localtime(ts)) if isinstance(ts, (int, float)) else "[?]"


def thinking_text(block: dict) -> str:
    """Text of a thinking block (decoded if `opaque_b64` holds utf-8 text; other vendors' ciphertext cannot be decoded → empty string)."""
    try:
        return base64.b64decode(block.get("opaque_b64") or "").decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""


class Fold:
    """Collect a run of "folded items" (thinking, tool calls and results) and emit it as **one line** before text / wake / error."""

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self.ts, self.thinking, self.tools, self.failed = None, 0, {}, 0

    def add_thinking(self, ts) -> None:
        self.ts = self.ts or ts
        self.thinking += 1

    def add_tool(self, ts, name: str) -> None:
        self.ts = self.ts or ts
        self.tools[name] = self.tools.get(name, 0) + 1

    def add_result(self, ts, is_error: bool) -> None:
        self.ts = self.ts or ts
        self.failed += 1 if is_error else 0

    def line(self) -> str:
        """Summary line of this run; empty string if nothing was collected. Clears after emitting."""
        parts = []
        if self.thinking:
            parts.append(f"thinking ×{self.thinking}")
        if self.tools:
            detail = ", ".join(f"{name} {n}" for name, n in self.tools.items())
            parts.append(f"tools ×{sum(self.tools.values())} ({detail})"
                         + (f", {self.failed} failed" if self.failed else ""))
        text = f"{stamp(self.ts)} · {' · '.join(parts)}" if parts else ""
        self.reset()
        return text


def render_logs(events: list, raw: bool) -> list:
    """Events → lines for people. `raw=False`: text as is, wakes / thinking / tools folded to one line each; `raw=True`: everything as is."""
    lines, fold = [], Fold()

    def flush() -> None:
        text = fold.line()
        if text:
            lines.append(text)

    for event in events:
        ts, type_, payload = event["ts"], event["type"], event["payload"]
        at = stamp(ts)
        if type_ == "user_message":
            flush()
            if "files" in payload:
                retry = f" (attempt {payload['attempt'] + 1})" if payload.get("attempt") else ""
                lines.append(f"{at} ← wake{retry}: {', '.join(payload.get('files') or []) or '(no waking files in the inbox)'}")
                if raw:
                    lines.append(str(payload.get("text") or ""))
            else:
                lines.append(f"{at} ← {payload.get('text') or ''}")
        elif type_ == "assistant_message":
            for block in payload.get("blocks") or []:
                kind = block.get("kind")
                if kind == "text":
                    flush()
                    lines.append(f"{at} {block.get('text') or ''}")
                elif kind == "thinking":
                    if raw:
                        lines.append(f"{at} (thinking) {thinking_text(block) or '(text cannot be decoded)'}")
                    else:
                        fold.add_thinking(ts)
                elif kind == "tool_use":
                    if raw:
                        lines.append(f"{at} → {block.get('name')} "
                                     f"{json.dumps(block.get('input') or {}, ensure_ascii=False)}")
                    else:
                        fold.add_tool(ts, str(block.get("name") or "tool"))
        elif type_ == "tool_result":
            if raw:
                mark = "✗" if payload.get("is_error") else "✓"
                lines.append(f"{at} {mark} {payload.get('name') or 'tool'}: {payload.get('inline') or ''}")
            else:
                fold.add_result(ts, bool(payload.get("is_error")))
        elif type_ == "error":
            flush()
            message = str(payload.get("message") or "")
            lines.append(f"{at} ! error ({payload.get('class') or '?'}): "
                         + (message if raw else (message.splitlines() or [""])[0]))
        else:                                   # user_note (conversation retirement note) etc.: one line
            flush()
            text = str(payload.get("text") or type_)
            lines.append(f"{at} · {text if raw else (text.splitlines() or [''])[0]}")
    flush()
    return lines


def do_logs(inst: Path, rounds: int, raw: bool, as_json: bool) -> dict:
    sid, events = read_tail(inst, rounds)
    context = roster.context_tokens(inst)
    last = events[-1]["ts"] if events else None
    result = {"ok": True, "instance": str(inst), "session": sid, "context_tokens": context,
              "last_ts": last, "events": events}
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return result
    head = [roster.name_of(inst), f"conversation {sid[:8]}…" if sid else "no conversation yet"]
    if last is not None:
        head.append(f"last activity {roster.ago(int(time.time() - last))}")
    if context:
        head.append(f"context {roster.kilo(context)}")
    if events and roster.session_expired(inst):
        head.append("expired: next wake starts a new conversation")          # what follows belongs to the old conversation
    print(" · ".join(head))
    for line in render_logs(events, raw):
        print(line)
    return result


# ── attention ────────────────────────────────────────────────────────

def attention_path(home: Path, inst: Path) -> Path:
    """Marker file of this instance: the file name is a digest of the instance path (instances in different groups may share a name; paths never do)."""
    return home / ATTENTION_DIR / (hashlib.sha1(str(inst).encode("utf-8")).hexdigest()[:16] + ".json")


def do_attention(inst: Path, text: str, as_json: bool = False) -> dict:
    """Ask the user to look at this instance: leave a marker in the global directory (one per instance, overwritten)."""
    home = roster.read_pointer(inst / roster.HOME_POINTER)
    if home is None or not home.is_dir():
        sys.exit(f"global directory not found (the {inst / roster.HOME_POINTER} pointer is missing or wrong); nowhere to put the marker")
    text = " ".join(text.split())[:ATTENTION_TEXT_MAX]      # keep one line only
    path = attention_path(home, inst)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"instance": str(inst), "name": roster.name_of(inst), "ts": round(time.time(), 3), "text": text}
    write_atomic(path, json.dumps(record, ensure_ascii=False) + "\n")
    result = {"ok": True, **record}
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("Noted: the user will see you marked in the UI; the mark disappears when they open your conversation. This does not interrupt you, and the user may not come right away.")
    return result


# ── scan ─────────────────────────────────────────────────────────────

REGISTRY_NAME = "registry.toml"
SCAN_LINE = re.compile(r"^scan[ \t]*=[ \t]*(?:true|false)[ \t]*$", re.M)


def do_scan(inst: Path, value: str, as_json: bool = False) -> dict:
    """Turn waking for this manager's own group on / off: rewrite the `scan = …` line of `<inst>/registry.toml`."""
    table = inst / REGISTRY_NAME
    if not table.is_file():
        sys.exit(f"no group table here ({table}): scan is for managers, it switches waking for the workers in your own registry.toml")
    want = value == "on"
    line = f"scan = {'true' if want else 'false'}"
    with open(table.with_name(table.name + ".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)              # the same lock every registry writer takes (read—modify—write)
        text = table.read_text(encoding="utf-8")
        first_table = re.search(r"^\[", text, re.M)   # top-level keys must come before the first [[instance]]
        match = SCAN_LINE.search(text)
        if match and (first_table is None or match.start() < first_table.start()):
            text = text[:match.start()] + line + text[match.end():]
        else:
            text = line + "\n\n" + text
        write_atomic(table, text)
    result = {"ok": True, "scan": want, "table": str(table)}
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Waking for your group is {'on' if want else 'off'} ({table})."
              + ("" if want else " Workers already running finish their turn; none is started until it is on again."))
    return result


# ── push ─────────────────────────────────────────────────────────────

def human_size(n: int) -> str:
    for unit, size in (("MB", 1024 * 1024), ("KB", 1024)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n} B"


def do_push(inst: Path, source: str, note: str, as_json: bool = False) -> dict:
    """Copy a file into `files/<id>/` in the global directory for the user to see in the UI.

    id = time + a short random part: sorting by name sorts by push time, and ids never collide. Copied into a temporary
    directory starting with `.` first and renamed after meta is written — the observer never lists a half-copied one.
    """
    home = roster.read_pointer(inst / roster.HOME_POINTER)
    if home is None or not home.is_dir():
        sys.exit(f"global directory not found (the {inst / roster.HOME_POINTER} pointer is missing or wrong); nowhere to put the file")
    path = Path(source).expanduser()
    if not path.exists():
        sys.exit(f"no such file: {source}")
    if not path.is_file():
        sys.exit(f"only single files can be pushed; this is not one: {source} (pack directories first)")
    size = path.stat().st_size
    if size > PUSH_MAX_BYTES:
        sys.exit(f"too large: {human_size(size)}; at most {human_size(PUSH_MAX_BYTES)} per file. "
                 f"Use a smaller one (lower image resolution, only the part to look at, compress), or just tell the user the path.")
    now = time.time()
    file_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + "-" + os.urandom(4).hex()
    root = home / FILES_DIR
    tmp = root / ("." + file_id)
    tmp.mkdir(parents=True)
    try:
        shutil.copyfile(path, tmp / FILE_DATA)
        record = {"id": file_id, "name": path.name, "instance": str(inst), "from": roster.name_of(inst),
                  "ts": round(now, 3), "size": size, "note": " ".join(note.split())[:PUSH_NOTE_MAX]}
        write_atomic(tmp / FILE_META, json.dumps(record, ensure_ascii=False) + "\n")
        os.replace(tmp, root / file_id)
    except OSError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        sys.exit(f"not pushed: {e}")
    result = {"ok": True, **record}
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Pushed to the user: {path.name} ({human_size(size)}). They can see it in the \"Files\" panel of the UI; "
              f"this does not interrupt you, and they may not look right away.")
    return result


# ── Command line ─────────────────────────────────────────────────────

USAGE = ("ops.py <stop|fresh> [name] [--json]\n"
         "       ops.py logs [name] [-n <turns>] [--raw] [--json]\n"
         "       ops.py attention [one-line note] [--json]\n"
         "       ops.py push <file> [one-line note] [--json]\n"
         "       ops.py scan on|off [--json]\n"
         "       ops.py jobs <command> <description> | list [--all] [-n <count>] [--json] | status <job id> | stop <job id|--all>")

HELP_TEXT = """
Operations on an instance. No name means yourself; a name is looked up in your group (see roster.py).

  stop [name]         interrupt the running turn; its messages get budget 0 and a `stopped:` line, so it does not
                      restart by itself (send a new message to continue)
  fresh [name]        start a new conversation at the next wake (the running turn is not affected)
  logs [name]         the last turns of the current conversation: what it said, tools folded to one line
    -n <turns>          how many turns (default 3)
    --raw               show wakes, thinking and tool input/output in full
  attention [note]    flag yourself for the user in the observer (until they open your conversation)
  push <file> [note]  copy a file (<= 20 MB) to the observer's Files panel for the user
  scan on|off         (managers) turn waking for your own group on or off
  jobs ...            background jobs run by the observer (the user must enable Jobs there):
    jobs '<command>' '<description>'   submit; a receipt arrives in your inbox when it finishes
    jobs list [--all] [-n <count>]     running jobs (--all adds recent finished ones)
    jobs status <job id> | stop <job id|--all>
  --json              machine-readable output
  -h, --help          show this help"""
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


JOBS_ACTIVE = ('queued', 'running', 'stopping')
JOBS_HISTORY_DEFAULT = 10               # finished jobs listed by `jobs list --all` without `-n`
JOBS_DESC_MAX = 120
JOBS_STATE_TEXT = {'queued': 'queued', 'running': 'running', 'stopping': 'stopping',
                   'done': 'done', 'failed': 'failed', 'cancelled': 'cancelled', 'interrupted': 'interrupted'}


def render_jobs_list(jobs: list, finished: int, show_all: bool) -> list[str]:
    """Job list → compact one-line summaries, so job history does not flood the context."""
    now = time.time()
    lines = []
    for job in jobs:
        state = str(job.get('state') or '?')
        label = JOBS_STATE_TEXT.get(state, state)
        if state == 'failed' and job.get('exit_code') is not None:
            label = f"{label}({job['exit_code']})"
        if state in JOBS_ACTIVE:
            ts = job.get('started_at') or job.get('created_at')
            when = roster.ago(max(0, int(now - ts))) if isinstance(ts, (int, float)) else '?'
        else:
            when = stamp(job.get('ended_at') or job.get('created_at'))
        desc = ' '.join(str(job.get('description') or '').split())
        if len(desc) > JOBS_DESC_MAX:
            desc = desc[:JOBS_DESC_MAX - 1] + '…'
        lines.append(f"{job.get('id', '?')}  {label}  {when}  {desc}")
    if not lines:
        if not show_all and finished > 0:
            return [f"No running background jobs ({finished} finished; see recent ones with ops.py jobs list --all)."]
        return ['No background jobs.']
    if not show_all and finished > 0:
        lines.append(f"({finished} more finished; see recent ones with ops.py jobs list --all)")
    elif show_all:
        shown_finished = sum(1 for j in jobs if j.get('state') not in JOBS_ACTIVE)
        if finished > shown_finished:
            lines.append(f"({finished} finished, only the latest {shown_finished} listed; more with -n <count>, details with ops.py jobs status <job id>)")
    return lines


def do_jobs(inst: Path, args: list[str]) -> int:
    if args == ['--help'] or args == ['-h']:
        print(HELP)
        return 0
    show_all, limit, as_json = False, JOBS_HISTORY_DEFAULT, False
    if not args or args[0] == 'list':
        opts, pos = parse_args(args[1:], value_opts=('-n',), flag_opts=('--all', '--json'))
        if pos:
            return _die(f"too many arguments for list: {' '.join(pos)}")
        show_all = '--all' in opts or '-n' in opts
        as_json = '--json' in opts
        if '-n' in opts:
            if not opts['-n'].isdigit() or int(opts['-n']) < 1:
                return _die(f"-n needs a positive integer: {opts['-n']}")
            limit = int(opts['-n'])
        action, fields = 'list', ({'all': True, 'limit': limit} if show_all else {})
    elif len(args) == 2 and args[0] in ('status', 'stop'):
        action, fields = args[0], {'id': args[1]}
    elif len(args) == 2 or (len(args) == 3 and args[0] == '--'):
        action, fields = 'submit', dict(zip(('command', 'description'), args[-2:]))
    else:
        return _die('jobs needs <command> <description>, or list / status / stop')
    home = roster.read_pointer(inst / HOME_POINTER)
    if home is None:
        print('the instance has no global directory pointer; cannot submit background jobs.', file=sys.stderr)
        return 1
    from jobs_client import request
    result = request(home, inst, action, **fields)
    if not result['ok']:
        print(result['error'], file=sys.stderr)
        return 1
    if action == 'submit':
        print('Background job accepted: ' + result['job']['id'])
    elif action == 'stop':
        print(f"Interrupted or asked to interrupt {result['stopped']} background jobs.")
    elif action == 'list':
        jobs = list(result.get('jobs') or [])
        finished = result.get('finished')
        if finished is None:
            # compatible with an old serve/jobs.py not yet restarted (does not know all/limit, does not return finished)
            active = [j for j in jobs if j.get('state') in JOBS_ACTIVE]
            terminal = [j for j in jobs if j.get('state') not in JOBS_ACTIVE]
            finished = len(terminal)
            jobs = (active + terminal[:limit]) if show_all else active
        if as_json:
            print(json.dumps(jobs, ensure_ascii=False))
        else:
            for line in render_jobs_list(jobs, int(finished), show_all):
                print(line)
    else:
        print(json.dumps(result.get('job'), ensure_ascii=False, indent=2))
    return 0


def main(argv: list) -> int:
    if argv[1:2] == ["jobs"]:
        return do_jobs(HERE, argv[2:])
    opts, pos = parse_args(argv[1:], value_opts=("-n",), flag_opts=("--json", "--raw"))
    if not pos:
        sys.exit(_die("an action is required: stop, fresh, logs, attention, push or scan"))
    action = pos[0]
    if action not in ("stop", "fresh", "logs", "attention", "push", "scan"):
        sys.exit(_die(f"unknown command: {action} (only stop / fresh / logs / attention / push / scan)"))
    if action == "scan":                        # only for yourself: your own group's table
        if "-n" in opts or "--raw" in opts:
            sys.exit(_die("-n / --raw only go with logs"))
        if pos[1:] not in (["on"], ["off"]):
            sys.exit(_die("scan needs on or off"))
        do_scan(HERE, pos[1], "--json" in opts)
        return 0
    if action in ("attention", "push"):         # only for yourself; all following words are the note (no quotes needed)
        if "-n" in opts or "--raw" in opts:
            sys.exit(_die("-n / --raw only go with logs"))
        if action == "attention":
            do_attention(HERE, " ".join(pos[1:]), "--json" in opts)
        else:
            if len(pos) < 2:
                sys.exit(_die("push needs a file"))
            do_push(HERE, pos[1], " ".join(pos[2:]), "--json" in opts)
        return 0
    if len(pos) > 2:
        sys.exit(_die(f"too many arguments: {' '.join(pos[2:])}"))
    name = pos[1] if len(pos) > 1 else None
    only_logs = [o for o in ("-n", "--raw") if o in opts]
    if action != "logs" and only_logs:
        sys.exit(_die(f"{', '.join(only_logs)} only go with logs"))
    rounds = LOGS_ROUNDS
    if "-n" in opts:
        if not opts["-n"].isdigit() or int(opts["-n"]) < 1:
            sys.exit(_die(f"-n needs a positive integer: {opts['-n']}"))
        rounds = int(opts["-n"])
    as_json = "--json" in opts
    inst = resolve(name)
    if action == "stop":
        return 0 if do_stop(inst, as_json).get("ok") else 1
    elif action == "fresh":
        do_fresh(inst, as_json)
    else:
        do_logs(inst, rounds, "--raw" in opts, as_json)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
