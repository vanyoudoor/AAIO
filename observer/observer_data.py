#!/usr/bin/env python3
"""observer_data.py — the observer's data layer: disk read projections, message sending, files/uploads, and control actions.

The display side only shows things and takes input; **all computation is here**: the instance tree, the one-line state, event **blocks**
(expanded / folded / foldable or not), the part being generated, `inbox/` snapshots, context use, pushed files, attachment uploads,
quota snapshots, and local control wrappers (watch / registry scan / ops / recruit / jobs). So it can be tested without the display
side (see dev/tests/test_observer_data.py).

Instances still do not know whether the observer is there.
"""
import base64
import gzip
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "instance" / "runtime"))
from inbox_read_evidence import OUTPUT_MAX, head_size, last_wake, read_versions, still_version
from budget_ledger import receive_if_ready

# ── knobs ────────────────────────────────────────────────────────────

REGISTRY = "registry.toml"          # one table = the instances under one manager
STATUS_NAME = "local/status.json"   # written by step.py: idle / request / tool / busy / backoff / stalled / stopped / hold / crashed
SESSION_POINTER = "local/session"   # id of the current conversation
DB_PARTS = ("local", "events.db")
STALLED_NAME = "STALLED.md"         # its presence means the instance has stopped
PREVIEW_NAME = "response.part"      # the response the provider client is writing (streaming preview)
RUNNING_DIR = "running"             # running markers and output of tools
CONFIG_POINTER = "local/config"     # which config block the instance uses: one line with the block name (written by recruit)
INSTANCE_DIR = ".aaio"          # name of the instance dir in the deploy layout
RECHECK_WINDOW = 10                 # recheck once only if the state was written less than this many seconds ago and the snapshot says no lock (see instance_state)
RUNNING_STATES = ("request",)       # status.json values meaning "this turn is running" (same as instance/runtime/roster.py)
LOCK_SCRIPT = "get_lock.py"         # the concurrency lock script in the global dir: the only one asked "is it really running"
LOCK_TIMEOUT = 5                    # max seconds to wait for one lock snapshot
RUN_PID = "local/run.pid"           # the old way when the lock cannot be asked: this pid is alive and its command line names this instance
WORKDIR_POINTER = "local/workdir"   # pointer written by recruit: the model's working dir = the deploy dir
INBOX_NAME = "inbox"
MAX_DEPTH = 12                      # max tree depth (against loops)
DEFAULT_BUDGET = 6                  # used when the user gives none; **no upper limit**, the user decides

TEXT_SHORT = 4000                   # max chars of a short text (wake text, notes, summaries)
ARGS_SHORT = 300                    # max chars of the argument summary when folded
FOLD_TEXT_MAX = 20000               # max chars of one expanded block (beyond: cut and marked truncated)
FOLD_LINES = 8                      # text / file blocks are foldable only beyond this many lines
FILE_SHORT = 2000                   # max chars of an inbox file body (for the inline preview in the list)
FILE_READ_MAX = 64 * 1024           # max bytes read from one inbox file
FILE_FULL_MAX = 512 * 1024          # full view in the overlay: read at most this many bytes (larger: cut and marked)
MESSAGE_FILES_MAX = 10              # max inbox files expanded per wake
CHARS_PER_TOKEN = 3                 # for token estimates: chars per token
REGISTRY_SCRIPT = Path(__file__).resolve().parent.parent / "instance" / "registry.py"   # the one registry writer (scan switch)
RUNTIME_REL = Path("runtime") / "run.py"   # the instance's copy of ③: how long a conversation may idle before replacement is whatever it says
TTL_LINE = re.compile(r"^SESSION_TTL_MINUTES\s*=\s*(\d+)", re.M)
DEFAULT_TTL_MINUTES = 50            # default when unreadable (same as SESSION_TTL_MINUTES in runtime/run.py)
FRESH_NAME = "local/fresh"          # left by `ops.py fresh` / the observer's fresh: new conversation at the next wake
RUNNING_LINES = 8                   # max lines of a tool output tail
OBSERVER_DIR = "observer"           # the observer's own things (drafts), never written into instances
DRAFT_NAME = "sent.jsonl"
DRAFT_MAX = 2000                    # roll the drafts once they exceed this many lines
DRAFT_KEEP = 500
IDENTITY_NAME = "IDENTITY.md"
# Tool declarations live with ④ in the instance's adapter/tools/ (the runtime in runtime/, the adapter in adapter/).
# The claude adapter has no such dir (its tools are built in and invisible to the observer), so that item is 0.
TOOLS_DIR = Path("adapter") / "tools"
READ_NAME = "read"                  # inbox/read/: read and moved by the model; the inbox snapshot counts but does not list them; bodies named by a wake are looked up here by name
LEGACY_READ_NAME = "done"           # this dir used to be done/ (renamed): count those in not-yet-upgraded instances too
POINTER_HOME = "local/home"
WATCH_PID = "watch.pid"              # watch's pid in the global dir: after sending, ask it to scan at once
WATCH_MARKER = "watch.py"            # to tell "is this pid still that watch"
WAKE_SIGNAL = signal.SIGUSR1         # signal asking watch to scan at once
SENDER_USER = "@user"                # a person (sent via the observer) in the `from:` header; leading `@` = outside the instances


class NotFound(Exception):
    """No such name in the tree (the HTTP layer turns it into 404)."""


# ── reading the disk: db and pointers ────────────────────────────────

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


def visible_files(d: Path) -> list:
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir()
                  if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp"))


def connect(inst: Path):
    db = inst.joinpath(*DB_PARTS)
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30) if db.is_file() else None


def current_session(inst: Path) -> str:
    return pointer_text(inst / SESSION_POINTER)


def read_events(conn, sid: str) -> list:
    if conn is None or not sid:
        return []
    rows = conn.execute("SELECT seq, ts, type, payload FROM events WHERE session_id=?"
                        " ORDER BY seq", (sid,)).fetchall()
    out = []
    for seq, ts, type_, blob in rows:
        try:
            payload = json.loads(gzip.decompress(blob))
        except (OSError, ValueError):
            payload = {"_broken": True}
        out.append({"seq": seq, "ts": ts, "type": type_, "payload": payload})
    return out


def read_conversation(inst: Path) -> tuple:
    """`(current conversation id, its events, db connection)`. Empty if there is no db; that is not an error."""
    conn = connect(inst)
    sid = current_session(inst)
    return sid, read_events(conn, sid), conn



def inbox_evidence_events(conn, sid: str, events: list[dict]) -> list[dict]:
    """Evidence uses the actual tool text; only this turn's overflowed results are filled in for inbox, history/UI blobs are not expanded."""
    wake = last_wake(events)
    if conn is None or not wake:
        return events
    # A JSON char escapes to at most 6 bytes; read only up to the evidence limit, never decompress without bound.
    limit = 6 * OUTPUT_MAX + 4096
    hydrated = []
    for e in events:
        if e["seq"] > wake["seq"] and e["type"] == "tool_result" and e["payload"].get("_blob_ref"):
            try:
                row = conn.execute("SELECT blob FROM event_blobs WHERE session_id=? AND seq=? AND length(blob)<=?",
                                   (sid, e["seq"], limit)).fetchone()
                if row:
                    with gzip.GzipFile(fileobj=io.BytesIO(row[0])) as compressed:
                        data = compressed.read(limit + 1)
                    if len(data) <= limit and isinstance(payload := json.loads(data), dict):
                        e = {**e, "payload": payload}
            except (sqlite3.OperationalError, OSError, EOFError, ValueError, RecursionError):
                pass
        hydrated.append(e)
    return hydrated


def conversation_key(inst: Path, sid: str) -> tuple:
    """Fingerprint of "has the current conversation changed": conversation id + (mtime, size) of the db file and its WAL.

    The db is in WAL mode: writes go to `-wal` first and reach the main file at checkpoints; watching both means any write changes the fingerprint.
    """
    db = inst.joinpath(*DB_PARTS)
    parts = [sid]
    for path in (db, db.with_name(db.name + "-wal")):
        try:
            st = path.stat()
            parts.append((st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append(None)
    return tuple(parts)


def session_status(conn, sid: str) -> str:
    if conn is None or not sid:
        return ""
    try:
        row = conn.execute("SELECT status FROM sessions WHERE id=?", (sid,)).fetchone()
    except sqlite3.Error:
        return ""
    return row[0] if row else ""


def ttl_minutes(inst: Path) -> int:
    """After how many idle minutes this instance's conversation is replaced: per its own `runtime/run.py`, default if unreadable."""
    try:
        m = TTL_LINE.search((inst / RUNTIME_REL).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        m = None
    return int(m.group(1)) if m else DEFAULT_TTL_MINUTES


def session_expired(inst: Path, events: list, ttl: int | None = None) -> bool:
    """The current conversation will be replaced at the next wake (same rule as the roster's `roster.session_expired`): the last event
    is older than the TTL, the tail is already a retirement note (same test as ③'s `Log.expired()`), or `fresh` was used. An empty conversation does not count.

    **Whether it is running is not considered**: a turn is never switched midway; the front end judges again with the state from tree.
    """
    if not events:
        return False
    if any((inst / name).exists() for name in (FRESH_NAME, "local/adapter-switch")):
        return True
    last = events[-1]
    if last["type"] == "user_note" and (last.get("payload") or {}).get("kind") == "retired":
        return True
    ts = last.get("ts")
    if ttl is None:
        ttl = ttl_minutes(inst)
    return isinstance(ts, (int, float)) and time.time() - ts > ttl * 60


def workdir_of(inst: Path) -> str:
    """The instance's working dir = the **deploy dir** (the `local/workdir` pointer written by recruit).

    Same rule as the adapter's `workdir()`: use the pointer if present; otherwise the parent for the
    `.aaio` layout (the instance dir itself for the old layout). **Independent of any conversation**: deployed means present,
    so freshly recruited instances that never got a message show it too.

    Do not confuse with `sessions.workspace`: that db column holds the **instance dir** (`…/app/.aaio`),
    `str(self.inst)` filled in when the session row was written, not the model's working dir.
    """
    where = pointer_text(inst / WORKDIR_POINTER)
    if where and Path(where).is_dir():
        return where
    return str(inst.parent if inst.name == INSTANCE_DIR else inst)


def config_provider(inst: Path) -> str:
    """Which config block the instance uses: read the `local/config` pointer (one line with the block name, written by recruit)."""
    return pointer_text(inst / CONFIG_POINTER)


# ── events → **blocks** for people (the front end only orders and folds) ──────
#
# One event renders into a list of blocks. Each block:
#   kind    head / thinking / text / tool_use / tool_result / file / error / note
#   text    expanded (as complete as possible, at most FOLD_TEXT_MAX chars)
#   folded  folded: **always one line**
#   fold    folded by default or not: thinking / tool calls / tool results are noise, folded by default
#   chars / lines  size of the block (from the full text, for people to judge)
# Folding affects display only, never the CLI session.


def lines_of(text) -> int:
    return len(str(text or "").splitlines())


def n_lines(n: int) -> str:
    """Line count for people (English UI)."""
    return f"{n} line" if n == 1 else f"{n} lines"


def short(text, limit: int = TEXT_SHORT) -> str:
    text = str(text or "").rstrip()
    return text if len(text) <= limit else text[:limit] + "…"


def cut(text, limit: int = FOLD_TEXT_MAX) -> tuple:
    """`(text, truncated?)`."""
    text = str(text or "").rstrip()
    return (text, False) if len(text) <= limit else (text[:limit] + "…", True)


def block(kind: str, text, folded=None, fold: bool = False, limit: int = FOLD_TEXT_MAX,
          **more) -> dict:
    text = str(text or "").rstrip()
    full, lines = len(text), lines_of(text)
    text, truncated = cut(text, limit)
    out = {"kind": kind, "text": text, "folded": folded if folded is not None else text,
           "fold": bool(fold), "chars": full, "lines": lines}
    if truncated:
        out["truncated"] = True
    out.update(more)
    return out


HEAD_KEYS = ("to", "from", "budget", "cc", "re", "subject", "type",
             "after", "stopped", "attach", "receipt-id")    # recognized message header keys


def _header_lines(lines: list) -> list:
    """Leading header block (`key: value` lines followed by a blank line) when at least one key is in `HEAD_KEYS`."""
    n = head_size(lines)
    if not n or n >= len(lines) or lines[n].strip():
        return []
    pairs = []
    for line in lines[:n]:
        key, _, value = line.partition(":")
        pairs.append((key.strip().lower(), value.strip()))
    if not any(k in HEAD_KEYS for k, _ in pairs):
        return []
    return pairs


def message_parts(raw) -> tuple:
    """Message file → `(header fields, body)` (shape: `key: value` lines + blank line + body).

    Only "consecutive header lines at the start (with at least one recognized key) + one blank line right after" count as headers;
    otherwise it is all body. inbox also holds files from elsewhere with no header at all; their body must not be eaten.
    """
    lines = str(raw or "").splitlines()
    pairs = _header_lines(lines)
    if not pairs:
        return {}, str(raw or "").strip()
    return dict(pairs), "\n".join(lines[len(pairs) + 1:]).strip()


def read_text_limited(path: Path, limit: int = FILE_READ_MAX) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def safe_name(name) -> bool:
    name = str(name or "")
    return bool(name) and name not in (".", "..") and Path(name).name == name


def budget_of(value):
    """The `budget:` header → int; `None` if absent (counts as 1)."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def sender_display(frm):
    """Sender display name: `@user` → `You`, `@system` → `System` (leading `@` = outside the instances).

    Affects only text for people (`from X` in the event stream, `from` in the inbox snapshot); the header keeps the original value.
    """
    return {"@user": "You", "@system": "System"}.get(frm, frm)


def note_of(frm, budget) -> str:
    frm = sender_display(frm)
    bits = [f"from {frm}" if frm else "unknown sender"]
    if budget is not None:
        bits.append(f"budget {budget}")
    return " · ".join(bits)


def file_block(name: str, note: str, body: str, source: str, frm=None, budget=None,
               attachments=None) -> dict:
    """Block for one inbox file: `── name (source · budget) ──` + body; with attachments, an extra `attachments`."""
    text = f"  ── {name} ({note}) ──"
    if body:
        text += "\n" + "\n".join("    " + row for row in str(body).splitlines())
    extra = {"name": name, "source": source}
    if frm is not None:
        extra["from"] = frm
    if budget is not None:
        extra["budget"] = budget
    if attachments:
        extra["attachments"] = [attachment_info(a) for a in attachments]
    return block("file", text, folded=f"[file {name} · {n_lines(lines_of(body))}]",
                 fold=lines_of(body) > FOLD_LINES, limit=FILE_SHORT * 2, **extra)


def message_path(inst, name: str):
    """Where a message file is on disk: `inbox/` first, then `inbox/read/` (`inbox/done/` in old instances);
    the model moves messages into read/ once read, so look there by file name too, or the body would "vanish". None if not found.
    Callers screen out names with paths via `safe_name` first."""
    if inst is None:
        return None
    for path in (inst / INBOX_NAME / name, inst / INBOX_NAME / READ_NAME / name,
                 inst / INBOX_NAME / LEGACY_READ_NAME / name):
        if path.is_file():
            return path
    return None


def inbox_file_block(inst, name, draft: dict = None) -> dict:
    """A file named by a wake: the body comes from the delivery draft first (what the observer sent), then the instance's
    `inbox/`, then `inbox/read/` (moved there once read)."""
    if not safe_name(name):
        return block("file", f"  ── {name} (invalid file name) ──", folded=f"[file {name}]",
                     name=str(name), source="invalid")
    record = (draft or {}).get(str(name))
    if record is not None:
        return file_block(name, note_of(record.get("from"), record.get("budget")),
                          str(record.get("text") or ""), "draft",
                          frm=sender_display(record.get("from")), budget=record.get("budget"),
                          attachments=record.get("attachments"))
    path = message_path(inst, name)
    if path is not None:
        raw = read_text_limited(path)
        head, body = message_parts(raw)
        return file_block(name, note_of(head.get("from"), budget_of(head.get("budget"))),
                          body, source_of(path), frm=sender_display(head.get("from")),
                          budget=budget_of(head.get("budget")), attachments=attach_values(raw))
    return file_block(name, "content unavailable", "", "missing")


def source_of(path: Path) -> str:
    """`inbox` (not read yet) or `read` (moved there once read)."""
    return "inbox" if path.parent.name == INBOX_NAME else "read"


def message_file(inst: Path, name: str, draft: dict = None) -> dict:
    """The **full original** of a message file, with the `to:` / `from:` / `budget:` headers, unstripped, read with a large cap.

    For the front end's full-text overlay (the list shows a header-stripped body cut to `FILE_SHORT`). The body is chosen as in
    `inbox_file_block` / `inbox_entry`: the delivery draft first (drafts store fields, not files, so the original is rebuilt in
    the message shape); then the file in the instance's `inbox/`, then `inbox/read/`; none = `missing`.
    """
    name = str(name or "")
    if not safe_name(name):
        return {"name": name, "source": "invalid", "text": "", "from": None,
                "budget": None, "size": None, "truncated": False}
    record = (draft or {}).get(name)
    if record is not None:
        text = (f"to: {record.get('instance') or ''}\n"
                f"from: {record.get('from') or SENDER_USER}\n"
                f"budget: {record.get('budget')}\n"
                + "".join(f"{ATTACH_KEY}: {a}\n" for a in (record.get("attachments") or []))   # attachment lines are rebuilt too
                + f"\n{str(record.get('text') or '').strip()}\n")
        return {"name": name, "source": "draft", "text": text,
                "from": sender_display(record.get("from")), "budget": record.get("budget"),
                "size": len(text.encode("utf-8")), "truncated": False}
    path = message_path(inst, name)
    if path is not None:
        raw = read_text_limited(path, FILE_FULL_MAX)
        try:
            size = path.stat().st_size
        except OSError:
            size = len(raw.encode("utf-8"))
        head, _ = message_parts(raw)
        out = {"name": name, "source": source_of(path), "text": raw,
               "from": sender_display(head.get("from")), "budget": budget_of(head.get("budget")),
               "size": size}
        if size > len(raw.encode("utf-8")):
            out["truncated"] = True
        return out
    return {"name": name, "source": "missing", "text": "", "from": None,
            "budget": None, "size": None, "truncated": False}


def tool_use_block(part: dict) -> dict:
    """Tool call: the expanded form puts description first, followed by the arguments **without description**.

    For black-box adapters that only report "name + a one-line argument summary", treat the summary as a summary
    and do not spread `{"args": "…"}` out for people.
    """
    name = str(part.get("name") or "?")
    args = part.get("input")
    args = args if isinstance(args, dict) else {"_invalid": args}
    description = str(args.get("description") or "").strip()
    if list(args) == ["args"]:
        description = str(args["args"]).strip()
        args = {}
    rest = {key: value for key, value in args.items() if key != "description"}
    rest_text = json.dumps(rest, ensure_ascii=False) if rest else ""
    summary = short(description or rest_text, ARGS_SHORT)
    text = f"  → {name}  {summary}"
    if description and rest_text:
        text += "\n  " + rest_text
    extra = {"name": name, "call_id": part.get("id")}
    if description:
        extra["description"] = description
    return block("tool_use", text, folded=f"[{name}] {summary}", fold=True, **extra)


def render_event(event: dict, inst: Path = None, draft: dict = None) -> list:
    """One event → list of blocks.

    `inst` is needed to look up inbox bodies on disk (the contract test calls the one-argument `render_event(event)`);
    `draft` is this instance's delivery drafts (file name → record).
    """
    stamp = time.strftime("%H:%M:%S", time.localtime(event.get("ts") or 0))
    head = f"[{event.get('seq', '?')}] {stamp} "
    payload = event.get("payload") or {}
    kind = event.get("type")
    if kind == "user_message":
        blocks = [block("head", head + "wake  " + short(payload.get("text", "")))]
        names = [str(n) for n in (payload.get("files") or [])]
        for name in names[:MESSAGE_FILES_MAX]:
            blocks.append(inbox_file_block(inst, name, draft))
        if len(names) > MESSAGE_FILES_MAX:
            blocks.append(block("text", f"  … {len(names) - MESSAGE_FILES_MAX} more files not shown"))
        return blocks
    if kind == "assistant_message":
        blocks = [block("head", head + "model")]
        for part in payload.get("blocks") or []:
            part_kind = part.get("kind")
            if part_kind == "thinking":
                try:
                    body = base64.b64decode(part.get("opaque_b64", "")).decode("utf-8", "replace")
                except (ValueError, TypeError):
                    body = "(unreadable)"
                blocks.append(block("thinking", f"(thinking · {part.get('provider', '?')}) " + body,
                                    folded=f"[thought · {n_lines(lines_of(body))}]", fold=True,
                                    provider=part.get("provider"), model=part.get("model")))
            elif part_kind == "text":
                body = str(part.get("text") or "")
                blocks.append(block("text", body, folded=f"[text · {n_lines(lines_of(body))}]",
                                    fold=lines_of(body) > FOLD_LINES))
            elif part_kind == "tool_use":
                blocks.append(tool_use_block(part))
        return blocks
    if kind == "tool_result":
        inline = str(payload.get("inline") or "")
        wrong = bool(payload.get("is_error"))
        # tool_use_id is the **only** proof of which call this result belongs to (the event layer has it, and the contract
        # requires it). Given to the front end, pairing need not rely on "result order = call order", a coincidence
        # that holds only when serial; once the backend runs tools in parallel, the order is scrambled.
        extra = {"is_error": wrong, "exit": payload.get("exit"),
                 "tool_use_id": payload.get("tool_use_id"), "name": payload.get("name")}
        if payload.get("blob"):
            extra["blob"] = payload["blob"]
        return [block("tool_result", head + f"result {'✗' if wrong else '✓'} {inline}",
                      folded=f"[result · {n_lines(lines_of(inline))}{' · error' if wrong else ''}]",
                      fold=True, **extra)]
    if kind == "user_note":
        return [block("note", head + "note  " + short(payload.get("text", "")),
                      note_kind=payload.get("kind"), next=payload.get("next"))]
    if kind == "error":
        return [block("error", head + f"error  {payload.get('class', '')}: {payload.get('message', '')}",
                      error_class=payload.get("class"), status=payload.get("status"))]
    return [block("head", head + str(kind) + " " + short(json.dumps(payload, ensure_ascii=False)))]


def metrics(inst: Path, sid: str, events: list, conn) -> dict:
    """The numbers in the one-line state (all computed from disk)."""
    tokens = 0
    for event in events:
        payload = event.get("payload") or {}
        if event["type"] != "assistant_message":
            continue
        usage = payload.get("usage") or {}
        if isinstance(usage, dict) and isinstance(usage.get("total_tokens"), int):
            tokens += usage["total_tokens"]
    return {"session": sid,
            # Always the config block name (`local/config`). Formerly the provider from thinking blocks came first; that is reported
            # by the adapter (claude / codex / pi), so the front end's "config" button flipped between adapter and block depending on thinking blocks.
            "provider": config_provider(inst),
            "workspace": workdir_of(inst),      # the deploy dir (not that session-table column; see workdir_of)
            "events": len(events),
            "tokens": tokens,
            "updated_at": events[-1]["ts"] if events else None}


FILES_DIR = "files"                 # under the global dir: files instances push to the user with `ops.py push`, one subdir per file
FILE_DATA = "data"                  # the content in the subdir (fixed name; the original file name is in meta, for display only)
FILE_META = "meta.json"
FILE_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")      # shape of ids: nothing else is accepted (they go into paths)
FILE_PREVIEW_MAX = 200 * 1024       # max bytes of a text file shown in the overlay (beyond: download it)
# Viewable directly as **images** in the browser (only shown via <img>; SVG via <img> runs no scripts)
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
               "webp": "image/webp", "svg": "image/svg+xml"}

# ── attachments: header `attach: <absolute path>`, the file under the receiving instance's `inbox/files/<message name>/` ──

ATTACH_KEY = "attach"
ATTACH_DIR = "files"                # subdir of `inbox/` for attachments (subdirs are not messages)
STAGING_DIR = ".staging"            # uploaded via the observer, not yet sent with a message: `inbox/files/.staging/<upload id>/<file name>`
UPLOAD_MAX = 20 * 1024 * 1024       # per-attachment cap, same as delivery and `ops.py push`
STAGING_TTL = 24 * 3600             # uploads unsent for a day are cleared at the next view / upload
UPLOAD_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")    # shape of upload ids (they go into paths)
UPLOAD_CHUNK = 256 * 1024
WITH_ATTACHMENTS = "(see attachments)"     # body when only attachments are sent, no text


def attach_values(raw) -> list:
    """The `attach:` header lines of a raw message (one per line, whole line). Headers are judged as in `message_parts`."""
    return [value for key, value in _header_lines(str(raw or "").splitlines())
            if key == ATTACH_KEY and value]


def is_image_name(name: str) -> bool:
    return "." in name and name.rsplit(".", 1)[-1].lower() in IMAGE_TYPES


def attachment_info(path_text: str) -> dict:
    """What the front end gets for one attachment: path, file name, size, whether it is an image, whether it still exists."""
    path = Path(str(path_text))
    try:
        size, exists = path.stat().st_size, path.is_file()
    except OSError:
        size, exists = None, False
    return {"path": str(path), "name": path.name, "size": size, "image": is_image_name(path.name),
            "exists": exists}


def attach_root(inst: Path) -> Path:
    return inst / INBOX_NAME / ATTACH_DIR


def clean_name(name) -> str:
    """File name of an upload: keep only the last part, drop control chars and leading dots; empty becomes file."""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip().lstrip(".")
    return name[:200] or "file"


def staged(inst: Path, clean: bool = True) -> list:
    """Uploads waiting in `.staging/`: newest last. With `clean`, expired and half-written ones are deleted along the way."""
    root = attach_root(inst) / STAGING_DIR
    out = []
    if not root.is_dir():
        return out
    now = time.time()
    for folder in sorted(root.iterdir()):
        files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")] \
            if folder.is_dir() and UPLOAD_ID.match(folder.name) else []
        try:
            mtime = folder.stat().st_mtime
        except OSError:
            continue
        if len(files) != 1:
            if clean and now - mtime > 600:         # broken / half-written: clear after ten minutes (may still be uploading)
                shutil.rmtree(folder, ignore_errors=True)
            continue
        if clean and now - mtime > STAGING_TTL:
            shutil.rmtree(folder, ignore_errors=True)
            continue
        f = files[0]
        out.append({"id": folder.name, "name": f.name, "size": f.stat().st_size, "mtime": int(mtime),
                    "image": is_image_name(f.name), "path": str(f.resolve())})
    return out


def file_kind(name: str, path: Path) -> str:
    """How the UI treats this file: `image` (view directly) / `text` (view as plain text) / `pdf` / `other` (download only).

    Images and PDFs by suffix; for the rest read a small head: decodable as utf-8 with no NUL means text. **HTML is just text too**:
    pushed files are model output and untrusted, never rendered as web pages.
    """
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in IMAGE_TYPES:
        return "image"
    if ext == "pdf":
        return "pdf"
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return "other"
    if b"\x00" in head:
        return "other"
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start < len(head) - 4:         # not "cut right in the middle of a char": really not utf-8
            return "other"
    return "text"


def pushed_file(home: Path, file_id: str):
    """A pushed file → `(metadata, content path)`; invalid / missing id gives `(None, None)`."""
    if not FILE_ID.match(str(file_id or "")):
        return None, None
    folder = Path(home) / FILES_DIR / file_id
    data = folder / FILE_DATA
    try:
        meta = json.loads((folder / FILE_META).read_text(encoding="utf-8"))
        size = data.stat().st_size
    except (OSError, ValueError):
        return None, None
    if not isinstance(meta, dict):
        return None, None
    name = str(meta.get("name") or file_id).replace("/", "_").replace("\\", "_")
    ts = meta.get("ts")
    return ({"id": file_id, "name": name, "from": str(meta.get("from") or ""),
             "ts": ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None,
             "size": size, "kind": file_kind(name, data), "note": str(meta.get("note") or "")}, data)


def pushed_ids(home: Path) -> list:
    """All valid ids under `files/`, newest first (ids start with the time, so reverse name order is reverse time order)."""
    try:
        names = [p.name for p in (Path(home) / FILES_DIR).iterdir() if p.is_dir()]
    except OSError:
        return []
    return sorted((n for n in names if FILE_ID.match(n)), reverse=True)


ATTENTION_DIR = "attention"         # under the global dir: "please take a look" marks instances leave with `ops.py attention`


def read_attention(home: Path) -> dict:
    """`{instance path: {"ts", "text", "file"}}`: the marks under the global dir's `attention/` (one file per instance).

    Matched by the **instance path written inside** the file, not the file name, which is just a unique name. Unreadable ones are skipped.
    """
    out = {}
    try:
        files = sorted((Path(home) / ATTENTION_DIR).glob("*.json"))
    except OSError:
        return out
    for path in files:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            key = str(Path(str(record["instance"])))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        ts = record.get("ts")
        out[key] = {"ts": ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None,
                    "text": str(record.get("text") or ""), "file": path}
    return out


def home_of(inst: Path):
    """The instance's global dir (the `local/home` pointer); None if unreadable."""
    text = pointer_text(inst / POINTER_HOME)
    return Path(text) if text else None


def lock_holders(home):
    """Set of instance paths holding a concurrency lock now; None if it cannot be asked (then show the state as written, no guessing).

    Same rule as `slot_holders()` in `instance/runtime/roster.py`: to know whether an instance is **really running a turn**,
    ask only `<global dir>/get_lock.py --snapshot --json`; file locks ignore PID namespaces.
    If it cannot be asked (no global dir, no such script, or an unrecognized reply), None; callers fall back themselves.
    """
    if not home:
        return None
    script = Path(home) / LOCK_SCRIPT
    if not script.is_file():
        return None
    try:
        proc = subprocess.run([sys.executable, str(script), "--snapshot", "--json", str(home)],
                              capture_output=True, text=True, timeout=LOCK_TIMEOUT)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        if proc.returncode == 0 and data.get("ok") is True:
            return {str(row["path"]) for row in data["slots"]
                    if row.get("held") and row.get("path")}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError,
            TypeError, AttributeError):
        pass
    return None


def running_by_pid(inst: Path) -> bool:
    """The old way when the lock cannot be asked (same as `instance/runtime/roster.py`): the `local/run.pid` process is still alive
    and its command line still names this instance. The observer runs **outside** PID namespaces, so this is accurate here.
    """
    try:
        pid = int((inst / RUN_PID).read_text(encoding="utf-8").strip())
        cmdline = proc_cmdline(pid)
    except (OSError, ValueError):
        return False
    return str(inst) in cmdline


def instance_state(inst: Path, holders=None) -> dict:
    """The instance's current state: step.py's status.json + whether STALLED.md exists + how many unread in inbox.

    **"The file says running" is shown only after checking**: state `request` without a concurrency lock now
    means that tick's process is gone (shutdown, killed, crashed), shown as `interrupted`, same rule as the roster.
    `holders` is asked once per global dir by the caller and passed in (`lock_holders`); asked here if not given.
    """
    state, stamp, hold, data = "unknown", None, None, {}
    try:
        data = json.loads((inst / STATUS_NAME).read_text(encoding="utf-8"))
        state = str(data.get("state") or "unknown")
        stamp = data.get("ts")
        if state == "hold":                     # until when and why (written by ③ together with hold)
            until = data.get("until")
            hold = {"until": until if isinstance(until, (int, float)) and not isinstance(until, bool) else None,
                    "reason": str(data.get("reason") or "")}
    except (OSError, ValueError, AttributeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if state in RUNNING_STATES:
        home = home_of(inst)
        seen = holders if holders is not None else lock_holders(home)
        if seen is None:                        # lock cannot be asked: fall back to run.pid (same as the roster)
            running = running_by_pid(inst)
        elif str(inst) in seen:
            running = True
        elif isinstance(stamp, (int, float)) and time.time() - stamp > RECHECK_WINDOW:
            running = False                     # the state was written long ago: the snapshot cannot predate it, no recheck needed
        else:
            # The snapshot says no, but it may predate this status read: at wake, ③ does take_lock first (recorded)
            # and writes request after, while the snapshot was taken before that. Recheck this "suspected interruption" **once** (this
            # time after the status read); only if still unlocked is it really interrupted; otherwise the front end flashes "interrupted" at wake.
            # Only a **just written** state can hit this race, so only those are rechecked (otherwise every poll runs the lock script once more).
            again = lock_holders(home)
            running = again is None or str(inst) in again
        if not running:
            state = "interrupted"               # the file still says running, but the instance holds no lock (or that process is gone)
    stalled = (inst / STALLED_NAME).is_file()
    if stalled:
        state = "stalled"
    since = _num(data.get("since"))                 # when this state was entered; fall back to ts if an old ③ did not write it
    if since is None:
        since = _num(stamp)
    age = int(time.time() - since) if since is not None else None
    raw = data.get("state")
    return {"state": state, "state_age": age, "since": since,
            "last_activity": last_activity(inst) if state in RUNNING_STATES + ("interrupted",) else None,
            "fails": _num(data.get("fails")) if raw == "backoff" else None,
            "next_at": _num(data.get("next_at")) if raw == "backoff" else None,
            "stalled": stalled, "hold": hold if state == "hold" else None,
            "inbox": len(visible_files(inst / INBOX_NAME))}


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def last_activity(inst: Path):
    """The latest moment of activity in this turn (same rule as the roster): the last event of the current conversation, `response.part`,
    `local/subagent.beat` (a subagent is working), the newest file in `outbox/`; the latest wins. None if none."""
    times = []
    for path in [inst / PREVIEW_NAME, inst / "local" / "subagent.beat", *visible_files(inst / "outbox")]:
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            pass
    sid = current_session(inst)
    db = inst.joinpath(*DB_PARTS)
    if sid and db.is_file():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                row = conn.execute("SELECT MAX(ts) FROM events WHERE session_id=?", (sid,)).fetchone()
            finally:
                conn.close()
            if row and _num(row[0]) is not None:
                times.append(row[0])
        except sqlite3.Error:
            pass
    return max(times) if times else None


# ── preview (only when the log does not cover that part yet) ──────────────

def pending_calls(events: list) -> list:
    for i in range(len(events) - 1, -1, -1):
        if events[i]["type"] == "assistant_message":
            done = {e["payload"].get("tool_use_id") for e in events[i + 1:]
                    if e["type"] == "tool_result"}
            return [b for b in events[i]["payload"].get("blocks") or []
                    if b.get("kind") == "tool_use" and b.get("id") not in done]
    return []


def stream_blocks(inst: Path) -> list:
    """Deltas of `response.part` assembled into blocks: one for thinking, one for text, one per tool call."""
    part = inst / PREVIEW_NAME
    if not part.is_file():
        return []
    try:
        text = part.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    thinking, body, calls, errors = [], [], [], []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "thinking_delta":
            thinking.append(item.get("text", ""))
        elif kind == "text_delta":
            body.append(item.get("text", ""))
        elif kind == "tool_call":
            calls.append(item)
        elif kind == "reset":                   # the half is void (retry)
            thinking, body, calls, errors = [], [], [], []
        elif kind == "error":
            errors.append(str(item.get("message", "")))
    blocks = []
    if thinking:
        thought = "".join(thinking)
        blocks.append(block("thinking", "(thinking) " + thought,
                            folded=f"[thought · {n_lines(lines_of(thought))}]", fold=True, streaming=True))
    if body:
        wrote = "".join(body)
        blocks.append(block("text", wrote, folded=f"[text · {n_lines(lines_of(wrote))}]",
                            fold=lines_of(wrote) > FOLD_LINES, streaming=True))
    blocks.extend(tool_use_block(call) for call in calls)
    blocks.extend(block("error", "(provider error) " + message) for message in errors)
    return blocks


def running_blocks(inst: Path, events: list) -> list:
    """While a tool call has no result yet, give the tail of the output it is writing."""
    blocks = []
    for call in pending_calls(events):
        try:
            text = (inst / RUNNING_DIR / f"{call.get('id')}.out").read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            continue
        tail = [row for row in text.splitlines() if row.strip()][-RUNNING_LINES:]
        if not tail:
            continue
        name = str(call.get("name") or "?")
        blocks.append(block("tool_result", f"result … {name}\n" + "\n".join(tail),
                            folded=f"[{name} running · last {n_lines(len(tail))}]", running=True))
    return blocks


# ── the registry tree (authoritative) ─────────────────────────────────────

def read_entries(table: Path) -> list:
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return [e for e in (data.get("instance") or []) if isinstance(e, dict) and e.get("path")]


def load_tree(home: Path) -> list:
    """Registry tree → flat rows with depth."""
    rows, seen = [], set()

    def walk(table: Path, depth: int) -> None:
        if depth > MAX_DEPTH or table in seen or not table.is_file():
            return
        seen.add(table)
        for entry in read_entries(table):
            path = Path(entry["path"])
            sub = path / REGISTRY
            rows.append({"name": entry.get("name") or path.name, "path": path,
                         "depth": depth, "has_children": sub.is_file()})
            if sub.is_file():
                walk(sub, depth + 1)

    walk(home / REGISTRY, 0)
    return rows


def read_table(table: Path) -> tuple:
    """Read one registry: returns (switch, entries, why unreadable). The switch defaults to off."""
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except OSError as e:
        return False, [], f"cannot open ({e})"
    except tomllib.TOMLDecodeError as e:
        return False, [], f"broken TOML ({e})"
    entries = [e for e in (data.get("instance") or []) if isinstance(e, dict) and e.get("path")]
    return data.get("scan") is True, entries, None


def registries(home: Path) -> list:
    """The whole tree's registries, one row each (the global table + the table in each manager's dir).

    Each row gives: table path, owner (`owner` is an instance name, `""` = global), group switch `scan`, readable or not (`error`),
    the entries under it, and "mismatch" warnings (dir missing / declared manager but without that table).
    """
    out, seen = [], set()

    def walk(table: Path, owner: str, owner_path: Path, depth: int) -> None:
        if depth > MAX_DEPTH or table in seen or not table.is_file():
            return
        seen.add(table)
        scan, entries, error = read_table(table)
        kids, problems = [], []
        for entry in entries:
            path = Path(entry["path"])
            name = str(entry.get("name") or path.name)
            sub = path / REGISTRY
            kids.append({"name": name, "path": str(path), "role": str(entry.get("role") or ""),
                         "exists": path.is_dir(), "has_table": sub.is_file()})
            if not path.is_dir():
                problems.append(f"{name}: the entry's dir no longer exists ({path})")
            elif entry.get("role") == "manager" and not sub.is_file():
                problems.append(f"{name}: declared a manager, but its dir has no {REGISTRY} ({path})")
        out.append({"path": str(table), "owner": owner, "owner_path": str(owner_path),
                    "scan": scan, "error": error, "instances": kids, "problems": problems})
        for entry in entries:
            path = Path(entry["path"])
            sub = path / REGISTRY
            if sub.is_file():
                walk(sub, str(entry.get("name") or path.name), path, depth + 1)

    walk(home / REGISTRY, "", home, 0)
    return out


def find_instance(home: Path, name: str):
    for row in load_tree(home):
        if row["name"] == name:
            return row["path"]
    return None


# ── drafts: what the observer itself sent ─────────────────────────────
#
# A sent message lands in the instance's inbox and is then moved or even deleted by the model; the log's `user_message`
# keeps only the file name. So the observer keeps a copy of the bodies it sent in **its own dir**
# (`<global dir>/observer/sent.jsonl`), never in the instance; instances still do not know whether the observer is there.

ERROR_NAME = "ERROR.md"             # step.py always writes this on error (`report_error`)
BACKLOG_MARK = "backlog"            # step.py's backlog notice: `outbox/backlog-<time>.md`


def draft_path(home) -> Path:
    return Path(home) / OBSERVER_DIR / DRAFT_NAME


def read_draft(home) -> list:
    try:
        rows = Path(draft_path(home)).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for row in rows:
        try:
            record = json.loads(row)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("name"):
            out.append(record)
    return out


def draft_for(home, instance: str) -> dict:
    """Messages this instance was sent: file name → draft (the last one wins for the same name)."""
    out = {}
    for record in read_draft(home):
        if record.get("instance") == instance:
            out[str(record["name"])] = record
    return out


def append_draft(home, record: dict) -> None:
    """Append one line; beyond DRAFT_MAX lines keep only the last DRAFT_KEEP (one rewrite)."""
    path = draft_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        rows = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(rows) > DRAFT_MAX:
        path.write_text("\n".join(rows[-DRAFT_KEEP:]) + "\n", encoding="utf-8")


# ── write path: sending one message ──────────────────────────────────

USER_DELIVERY_LOCK = threading.Lock()


def write_message(inst: Path, text: str, budget: int = DEFAULT_BUDGET, name: str = "",
                  uploads: list = None) -> tuple:
    with USER_DELIVERY_LOCK:
        return _write_message(inst, text, budget, name, uploads)


def _write_message(inst: Path, text: str, budget: int = DEFAULT_BUDGET, name: str = "",
                  uploads: list = None) -> tuple:
    """Write one user message into inbox → (path, list of absolute attachment paths).

    With attachments (`uploads` = staging entries): **first** move them from `.staging/` to `inbox/files/<message name>/`
    (same names get -2), **then** write the message: the same order as delivery, so attachments exist when the instance sees the message.
    """
    inbox = inst / INBOX_NAME
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())   # local time, same as delivery file names
    path = inbox / f"{stamp}-user.md"
    serial = 2
    while (any((d / path.name).exists() for d in (inbox, inbox / READ_NAME, inbox / LEGACY_READ_NAME))
           or (attach_root(inst) / path.stem).exists()):  # the previous one in the same second may already be archived
        path = inbox / f"{stamp}-user-{serial}.md"
        serial += 1
    placed = []
    if uploads:
        folder = attach_root(inst) / path.stem
        folder.mkdir(parents=True)
        for up in uploads:
            src = Path(up["path"])
            target, n = folder / src.name, 2
            while target.exists():
                target = folder / f"{src.stem}-{n}{src.suffix}"
                n += 1
            os.replace(src, target)
            shutil.rmtree(src.parent, ignore_errors=True)
            placed.append(str(target.resolve()))
    lines = [f"to: {name or inst.name}", f"from: {SENDER_USER}", f"budget: {int(budget)}"]
    lines += [f"{ATTACH_KEY}: {p}" for p in placed]
    body = "\n".join(lines) + f"\n\n{text.strip() or WITH_ATTACHMENTS}\n"
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)
    return path, placed


# ── a nudge: after sending, ask watch to scan at once (a helper; no effect if watch is not there) ──

def watch_state(home: Path) -> dict:
    """Is watch running: read `watch.pid` in the global dir, then check that pid is still watch."""
    try:
        pid = int((home / WATCH_PID).read_text(encoding="utf-8").strip())
        cmdline = proc_cmdline(pid)
    except (OSError, TypeError, ValueError):
        return {"running": False, "pid": None}
    if WATCH_MARKER not in cmdline:
        return {"running": False, "pid": None}
    return {"running": True, "pid": pid}


def poke(home: Path) -> bool:
    """After sending, ask watch to scan at once, so the user need not wait for the next round (up to 60 s).

    Sends one signal and **does not wait**. This is a **helper**: watch absent, pid not watch, signal failed…
    any error just means "not nudged"; the message is already in `inbox/` and watch handles it next round anyway.
    Returns whether a signal was really sent; whether that round starts this instance is still up to watch's group switch.
    Setting `AAIO_TEST_NO_POKE` skips it entirely (for regression / self-tests that control timing by hand).
    """
    if os.environ.get("AAIO_TEST_NO_POKE"):
        return False
    state = watch_state(home)
    if not state["running"]:
        return False
    try:
        os.kill(state["pid"], WAKE_SIGNAL)
    except OSError:
        return False
    return True


# ── context use and inbox snapshot (readings for people) ─────────────

def model_chars(events: list) -> int:
    """Rough chars of these events as a model would see them (`error` / `user_note` are for people and not counted;
    thinking blocks count by decoded text)."""
    total = 0
    for event in events:
        payload = event.get("payload") or {}
        if event["type"] == "user_message":
            total += len(str(payload.get("text") or ""))
        elif event["type"] == "assistant_message":
            for part in payload.get("blocks") or []:
                part_kind = part.get("kind")
                if part_kind == "text":
                    total += len(str(part.get("text") or ""))
                elif part_kind == "thinking":
                    try:
                        total += len(base64.b64decode(part.get("opaque_b64", ""))
                                     .decode("utf-8", "replace"))
                    except (ValueError, TypeError):
                        pass
                elif part_kind == "tool_use":
                    total += len(json.dumps(part.get("input"), ensure_ascii=False))
        elif event["type"] == "tool_result":
            total += len(str(payload.get("inline") or ""))
    return total


def inbox_entry(path: Path, logged: set, versions: dict, draft: dict) -> dict:
    """One file in inbox → one reading (body from the file itself, `to:/from:/budget:` headers stripped)."""
    raw = read_text_limited(path)
    head, body = message_parts(raw)
    frm, budget = sender_display(head.get("from")), budget_of(head.get("budget"))
    if path.name == ERROR_NAME:
        kind = "error"
    elif BACKLOG_MARK in path.name:
        kind = "backlog"
    elif path.name in draft:
        kind = "user"
    elif frm:
        kind = "peer"
    else:
        kind = "unknown"
    text, truncated = cut(body, FILE_SHORT)
    try:
        stat = path.stat()
        size, mtime = stat.st_size, int(stat.st_mtime)
    except OSError:
        size, mtime = len(body), None
    entry = {"name": path.name, "kind": kind,
             "state": "read_pending" if path.name in versions and still_version(path, versions[path.name]) else "unread",
             "in_log": path.name in logged,
             "from": frm, "budget": budget, "type": head.get("type"),
             "wakes": budget != 0,
             "size": size, "mtime": mtime, "chars": len(body), "text": text}
    if truncated:
        entry["truncated"] = True
    attachments = attach_values(raw)
    if attachments:
        entry["attachments"] = [attachment_info(a) for a in attachments]
    return entry


# ── backend: actions ─────────────────────────────────────────────────────────

class Backend:
    """The observer backend. Every action returns a JSON shape ready for the front end / command line."""

    def __init__(self, home, jobs=None):
        self.home = Path(home)
        self.jobs = jobs
        self._metrics = {}                      # instance path → (conversation fingerprint, metrics): do not reread the whole log if unchanged

    def metrics_of(self, inst: Path) -> dict:
        """A cache over `metrics()`: `/api/tree` runs every second and cannot decode every instance's whole conversation each time.

        If the fingerprint (`conversation_key`) is unchanged, reuse the last one; the working dir is read fresh each time (the pointer may change).
        """
        key = conversation_key(inst, current_session(inst))
        cached = self._metrics.get(str(inst))
        if cached is None or cached[0] != key:
            sid, events, conn = read_conversation(inst)
            try:
                cached = (key, metrics(inst, sid, events, conn))
            finally:
                if conn is not None:
                    conn.close()
            self._metrics[str(inst)] = cached
        return dict(cached[1], workspace=workdir_of(inst),
                    provider=config_provider(inst),
                    adapter=pointer_text(inst / ADAPTER_POINTER) or None)

    def instance(self, name: str) -> Path:
        path = find_instance(self.home, name)
        if path is None:
            raise NotFound(f"no instance named {name} in the tree")
        return path

    def tree(self) -> dict:
        out = []
        running_jobs, jobs_by_instance = self.jobs.snapshot() if self.jobs else (False, {})
        attention = read_attention(self.home)
        holders = lock_holders(self.home)       # asked once per tree: check whether "request" is really running
        for row in load_tree(self.home):
            inst = row["path"]
            item = {"name": row["name"], "depth": row["depth"],
                    "has_children": row["has_children"], "path": str(inst),
                    "scan": read_table(inst / REGISTRY)[0] if row["has_children"] else None}
            item["jobs"] = jobs_by_instance.get(str(inst.resolve()), [])
            item.update(instance_state(inst, holders))
            item.update(self.metrics_of(inst))
            mark = attention.get(str(inst))         # it asks the user to take a look (`ops.py attention`)
            item["attention"] = {"ts": mark["ts"], "text": mark["text"]} if mark else None
            out.append(item)
        ids = pushed_ids(self.home)             # for the "Files" panel: only the count and newest id; the front end fetches the list when they change
        return {"home": str(self.home), "instances": out,
                "jobs": {"available": self.jobs is not None, "running": running_jobs},
                "files": {"count": len(ids), "latest": ids[0] if ids else None}}

    def events(self, name: str, after: int = 0) -> dict:
        inst = self.instance(name)
        sid, events, conn = read_conversation(inst)
        try:
            draft = draft_for(self.home, name)
            fresh = [e for e in events if e["seq"] > after
                     and not (e["type"] == "user_note" and e["payload"].get("kind") == "auto_read")]
            return {"instance": name, "session": sid,
                    "session_status": session_status(conn, sid),
                    "last_seq": events[-1]["seq"] if events else 0,
                    "events": [{"seq": e["seq"], "ts": e["ts"], "type": e["type"],
                                "blocks": render_event(e, inst, draft)} for e in fresh]}
        finally:
            if conn is not None:
                conn.close()

    def preview(self, name: str) -> dict:
        inst = self.instance(name)
        sid, events, conn = read_conversation(inst)
        try:
            blocks, kind = [], None
            # look at response.part only if the log's last entry is "input to the model" (request in flight)
            if events and events[-1]["type"] != "assistant_message":
                blocks = stream_blocks(inst)
                if blocks:
                    kind = "stream"
            more = running_blocks(inst, events)
            if more:
                kind = "tool"
                blocks = blocks + more
            return {"instance": name, "kind": kind, "blocks": blocks}
        finally:
            if conn is not None:
                conn.close()

    def inbox(self, name: str) -> dict:
        """Which messages are still on disk, whether their bodies were read, whether they are in the wake log (independent signals).

        Archived `read/` (incl. old `done/`) is only counted, not listed to the front end.
        """
        inst = self.instance(name)
        sid, events, conn = read_conversation(inst)
        try:
            logged = set()
            for event in events:
                if event["type"] == "user_message":
                    logged.update(str(f) for f in (event["payload"].get("files") or []))
            draft = draft_for(self.home, name)
            directory = inst / INBOX_NAME
            evidence_events = None
            for _ in range(2):  # a move may be under way right now: avoid counting a file in both the list and the archive count
                paths = visible_files(directory)
                if paths and evidence_events is None:
                    evidence_events = inbox_evidence_events(conn, sid, events)
                versions = read_versions(paths, evidence_events or [])
                files = [inbox_entry(path, logged, versions, draft) for path in paths]
                archived = sum(len(visible_files(directory / d)) for d in (READ_NAME, LEGACY_READ_NAME))
                if paths == visible_files(directory):
                    break
            return {"instance": name, "session": sid, "count": len(files),
                    "read_count": archived, "files": files}
        finally:
            if conn is not None:
                conn.close()

    def context(self, name: str) -> dict:
        """Roughly how big the next request is: chars of the three parts + the **real** token count of the latest request.

        Without an exact anchor (the fake client gives no usage), only the char-based token estimate; no guessing the context window,
        and no percentage.
        """
        inst = self.instance(name)
        sid, events, conn = read_conversation(inst)
        try:
            system_chars = len(read_text_limited(inst / IDENTITY_NAME))
            tools_chars = sum(len(read_text_limited(path))
                              for path in sorted((inst / TOOLS_DIR).glob("*.json")))
            events_chars = model_chars(events)
            # Anchor = the latest reply with a real `prompt_tokens`; only if there is none, fall back to the latest with just
            # `total_tokens` (detail only, not used in the estimate). Same rule as the roster's `roster.context_tokens`.
            pinned = loose = None
            for event in events:
                usage = (event.get("payload") or {}).get("usage")
                if event["type"] != "assistant_message" or not isinstance(usage, dict):
                    continue
                prompt = usage.get("prompt_tokens")
                exact = isinstance(prompt, int) and not isinstance(prompt, bool) and prompt > 0
                if not exact and usage.get("total_tokens") is None:
                    continue
                found = {"seq": event["seq"], "ts": event["ts"],
                         "prompt_tokens": prompt if exact else None,
                         "completion_tokens": usage.get("completion_tokens"),
                         "total_tokens": usage.get("total_tokens")}
                if exact:
                    pinned = found
                else:
                    loose = found
            pinned = pinned or loose
            added = model_chars([e for e in events
                                 if pinned and e["seq"] > pinned["seq"]]) if pinned else 0
            total = system_chars + tools_chars + events_chars
            if pinned and pinned["prompt_tokens"]:
                estimate = pinned["prompt_tokens"] + round(added / CHARS_PER_TOKEN)
            else:
                estimate = round(total / CHARS_PER_TOKEN)
            ttl = ttl_minutes(inst)
            return {"instance": name, "session": sid,
                    "session_status": session_status(conn, sid),
                    "parts": {"system": {"chars": system_chars},
                              "tools": {"chars": tools_chars},
                              "events": {"chars": events_chars},
                              "total": {"chars": total}},
                    "pinned": pinned, "added_chars": added,
                    "estimate_tokens": estimate, "chars_per_token": CHARS_PER_TOKEN,
                    "events": len(events),
                    "last_event_ts": events[-1]["ts"] if events else None,
                    "ttl_minutes": ttl,
                    "expired": session_expired(inst, events, ttl)}
        finally:
            if conn is not None:
                conn.close()

    def file(self, name: str, file_name: str) -> dict:
        """Full original of a message file (for the full-text overlay), with `to:/from:/budget:` headers, nothing stripped or cut."""
        inst = self.instance(name)
        return dict(message_file(inst, file_name, draft_for(self.home, name)), instance=name)

    def inbox_action(self, name: str, file_name: str, action: str) -> dict:
        """Delete one message, or mark it read, in inbox (moved into `inbox/read/`)."""
        inst = self.instance(name)
        if action not in ("delete", "read"):
            raise ValueError("action must be delete or read")
        if not isinstance(file_name, str) or not safe_name(file_name) or file_name.startswith("."):
            raise ValueError(f"bad file name: {file_name}")
        inbox_dir = inst / INBOX_NAME
        path = inbox_dir / file_name
        if path.is_symlink() or not path.is_file():
            raise NotFound(f"{file_name} is not in inbox (maybe archived or deleted)")
        if action == "delete":
            try:
                path.unlink()
            except FileNotFoundError:
                raise NotFound(f"{file_name} is not in inbox (maybe archived or deleted)") from None
            return {"ok": True, "instance": name, "name": file_name, "action": "delete"}
        done = inbox_dir / READ_NAME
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
        except FileNotFoundError:
            raise NotFound(f"{file_name} is not in inbox (maybe archived or deleted)") from None
        return {"ok": True, "instance": name, "name": file_name, "action": "read",
                "archived_as": target.name}

    def send(self, name: str, text: str, budget: int = DEFAULT_BUDGET,
             wake: bool = True, attachments=None) -> dict:
        inst = self.instance(name)
        if attachments is None:
            attachments = []
        if not isinstance(attachments, list) or not all(isinstance(a, str) for a in attachments):
            raise ValueError("attachments must be a list of upload ids")
        waiting = {u["id"]: u for u in staged(inst, clean=False)}
        missing = [a for a in attachments if a not in waiting]
        if missing:
            raise ValueError(f"these uploads are gone (expired or already sent): {', '.join(missing)}")
        uploads = [waiting[a] for a in dict.fromkeys(attachments)]
        if not str(text or "").strip() and not uploads:
            raise ValueError("the message is empty")
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            raise ValueError("budget must be an integer of at least 0")       # no upper limit; decimals, negatives and other types are rejected
        path, placed = write_message(inst, str(text or ""), budget, name, uploads)
        receive_if_ready(inst, path.name, budget)
        record = {"ts": int(time.time()), "instance": name, "name": path.name,
                  "from": SENDER_USER, "budget": budget, "text": str(text or "").strip() or WITH_ATTACHMENTS}
        if placed:
            record["attachments"] = placed
        append_draft(self.home, record)
        # After sending, ask watch to scan at once (`wake` is a switch the front end may pass; `budget: 0` = notify only, no wake, no need to nudge).
        woke = bool(wake) and budget != 0 and poke(self.home)
        message = dict(record, state="unread")
        message["from"] = sender_display(record["from"])
        if placed:
            message["attachments"] = [attachment_info(p) for p in placed]
        return {"ok": True, "instance": name, "path": str(path), "budget": budget,
                "woke": woke, "message": message}

    def _run_script(self, script: Path, args: list, *, missing: str, timeout: int,
                    timeout_error: str, start_error: str, via_python: bool = True):
        """Run one repo/global/instance helper script. → `(proc, None)` or `(None, error_message)`."""
        if not script.is_file():
            return None, missing
        argv = [sys.executable, str(script), *args] if via_python else [str(script), *args]
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout), None
        except subprocess.TimeoutExpired:
            return None, timeout_error
        except OSError as e:
            return None, f"{start_error}: {e}"

    def stop_watch(self) -> dict:
        """Stop this watch (= global pause): run `watch.py <root table> --stop` in the global dir.

        Once stopped **no wake takes effect** (senders' pokes cannot reach it either); restart watch to resume.
        """
        watch = self.home / "watch.py"
        proc, err = self._run_script(
            watch, [str(self.home / REGISTRY), "--stop"],
            missing=f"{watch} not found (was the global dir set up by init?)",
            timeout=30, timeout_error="watch.py --stop timed out", start_error="cannot start watch.py")
        if err is not None:
            return {"ok": False, "error": err}
        return {"ok": proc.returncode == 0, "output": (proc.stdout + proc.stderr).strip()}

    def start_watch(self) -> dict:
        """Start watch (resident): run `watch.py <root table> --daemon` in the global dir.

        Together with `stop_watch` it forms the front end's **start/pause switch**. If a watch is already running, `watch.py` itself
        refuses (single-instance lock, exit 1), reported as is. Whether it started is judged **by the pid file**: `--daemon` double-forks,
        and only once the child has written `watch.pid` is it really up, so wait a little here.
        """
        watch = self.home / "watch.py"
        proc, err = self._run_script(
            watch, [str(self.home / REGISTRY), "--daemon"],
            missing=f"{watch} not found (was the global dir set up by init?)",
            timeout=30, timeout_error="watch.py --daemon timed out", start_error="cannot start watch.py")
        if err is not None:
            return {"ok": False, "error": err}
        state = {"running": False, "pid": None}
        for _ in range(20):                     # wait for the child to write the pid file (up to 2 s)
            state = watch_state(self.home)
            if state["running"]:
                break
            time.sleep(0.1)
        output = (proc.stdout + proc.stderr).strip()
        if not state["running"]:
            return {"ok": False, "running": False, "pid": None,
                    "error": output or f"did not start (see {self.home / 'watch.log'})"}
        return {"ok": True, "running": True, "pid": state["pid"], "error": None, "output": output}

    def registries(self) -> dict:
        """The whole tree's registries + their switches + whether watch is running (for the front end's switches and pause button)."""
        return {"home": str(self.home), "watch": watch_state(self.home),
                "registries": registries(self.home)}

    def set_scan(self, path: str, scan: bool) -> dict:
        """Turn one registry on / off (runs the repo's `instance/registry.py <table> scan on|off`).

        Only tables **in this tree** are accepted (the path must be found in `registries(home)`); no door for arbitrary paths.
        """
        target = Path(path).expanduser().resolve()
        known = {Path(row["path"]).resolve() for row in registries(self.home)}
        if target not in known:
            return {"ok": False, "error": f"no such table in this tree: {path}"}
        script = REGISTRY_SCRIPT
        proc, err = self._run_script(
            script, [str(target), "scan", "on" if scan else "off"],
            missing=f"{script} not found (incomplete checkout?)",
            timeout=30, timeout_error="registry.py scan timed out", start_error="cannot start registry.py")
        if err is not None:
            return {"ok": False, "error": err}
        if proc.returncode != 0:
            return {"ok": False, "error": (proc.stderr or proc.stdout).strip()
                    or f"registry.py exited {proc.returncode}"}
        return {"ok": True, "scan": scan, "error": None,
                "output": (proc.stdout + proc.stderr).strip()}

    # ── files instances pushed to the user (`ops.py push`) ──

    def files(self) -> dict:
        """Pushed files, newest first: each `id / name / from / ts / size / kind / note`, plus the total size."""
        out = []
        for file_id in pushed_ids(self.home):
            meta, _data = pushed_file(self.home, file_id)
            if meta:
                out.append(meta)
        return {"files": out, "count": len(out), "total_bytes": sum(f["size"] for f in out)}

    def pushed(self, file_id: str) -> dict:
        """One file as shown in the overlay: text types with content (at most `FILE_PREVIEW_MAX` bytes), others metadata only."""
        meta, data = pushed_file(self.home, file_id)
        if meta is None:
            raise NotFound(f"no such file: {file_id}")
        out = dict(meta, text=None, truncated=False)
        if meta["kind"] == "text":
            with open(data, "rb") as f:
                raw = f.read(FILE_PREVIEW_MAX + 1)
            out["truncated"] = len(raw) > FILE_PREVIEW_MAX
            out["text"] = raw[:FILE_PREVIEW_MAX].decode("utf-8", errors="ignore")
        return out

    # ── attachments: upload into staging, list / withdraw, read by path ──────────

    def upload(self, name: str, filename, stream, length: int) -> dict:
        """Store the request body as is in `<instance>/inbox/files/.staging/<upload id>/<file name>` (streamed, temp name first)."""
        inst = self.instance(name)
        if not isinstance(length, int) or length <= 0:
            raise ValueError("the file is empty")
        if length > UPLOAD_MAX:
            raise ValueError(f"file too large: the limit is {UPLOAD_MAX // (1024 * 1024)} MB")
        staged(inst)                                    # clear expired ones along the way
        fname = clean_name(filename)
        upload_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(4).hex()
        folder = attach_root(inst) / STAGING_DIR / upload_id
        folder.mkdir(parents=True)
        tmp = folder / ".part"
        left = length
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = stream.read(min(UPLOAD_CHUNK, left))
                    if not chunk:
                        raise ValueError("the upload was interrupted")
                    f.write(chunk)
                    left -= len(chunk)
            os.replace(tmp, folder / fname)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        target = folder / fname
        return {"ok": True, "instance": name, "id": upload_id, "name": fname, "size": length,
                "image": is_image_name(fname), "path": str(target.resolve())}

    def uploads(self, name: str) -> dict:
        """Uploads waiting in this instance's staging area (listed by the attachment menu, counted by the badge)."""
        items = staged(self.instance(name))
        return {"instance": name, "count": len(items), "uploads": items}

    def delete_upload(self, name: str, upload_id: str) -> dict:
        inst = self.instance(name)
        if not UPLOAD_ID.match(str(upload_id or "")):
            raise NotFound(f"no such upload: {upload_id}")
        folder = attach_root(inst) / STAGING_DIR / upload_id
        if not folder.is_dir():
            raise NotFound(f"no such upload: {upload_id}")
        shutil.rmtree(folder, ignore_errors=True)
        return {"ok": not folder.exists(), "id": upload_id}

    def attachment(self, name: str, path_text) -> tuple:
        """Read an attachment by absolute path, **only** files under this instance's `inbox/files/`. → (metadata, path, Content-Type)."""
        inst = self.instance(name)
        root = attach_root(inst).resolve()
        try:
            path = Path(str(path_text or "")).resolve()
        except (OSError, RuntimeError):
            raise NotFound("no such attachment") from None
        if not path.is_relative_to(root) or path == root or not path.is_file():
            raise NotFound("no such attachment")
        ext = path.name.rsplit(".", 1)[-1].lower() if "." in path.name else ""
        return {"name": path.name}, path, IMAGE_TYPES.get(ext) or "application/octet-stream"

    def pushed_raw(self, file_id: str) -> tuple:
        """`(metadata, content path, Content-Type to use)`: images get their image type, everything else a binary stream."""
        meta, data = pushed_file(self.home, file_id)
        if meta is None:
            raise NotFound(f"no such file: {file_id}")
        ext = meta["name"].rsplit(".", 1)[-1].lower() if "." in meta["name"] else ""
        mime = IMAGE_TYPES.get(ext) if meta["kind"] == "image" else None
        return meta, data, mime or "application/octet-stream"

    def delete_file(self, file_id: str) -> dict:
        """Delete one pushed file (the copy in the global dir; the instance's original file is unaffected)."""
        if not FILE_ID.match(str(file_id or "")):
            raise NotFound(f"no such file: {file_id}")
        folder = self.home / FILES_DIR / file_id
        if not folder.is_dir():
            raise NotFound(f"no such file: {file_id}")
        shutil.rmtree(folder, ignore_errors=True)
        return {"ok": not folder.exists(), "id": file_id}

    def delete_all_files(self) -> dict:
        """Delete all pushed files. Only subdirs with valid ids are deleted; nothing else under `files/` is touched."""
        removed = 0
        for file_id in pushed_ids(self.home):
            shutil.rmtree(self.home / FILES_DIR / file_id, ignore_errors=True)
            removed += 1
        return {"ok": True, "removed": removed}

    def seen(self, name: str) -> dict:
        """The user opened this instance's conversation: delete its "please take a look" mark.

        What is deleted is a file under the **global dir's** `attention/`, not the instance's; the observer stays read-only toward instances.
        No mark also counts as success (opening an instance that never asked is common).
        """
        inst = self.instance(name)
        mark = read_attention(self.home).get(str(inst))
        if mark:
            try:
                mark["file"].unlink()
            except OSError as e:
                return {"ok": False, "error": f"cannot delete the mark: {e}"}
        return {"ok": True, "instance": name, "cleared": bool(mark)}

    def toggle_jobs(self, enable: bool) -> dict:
        if self.jobs is None:
            return {"ok": False, "error": "the background executor is only provided by serve.py."}
        return self.jobs.start() if enable else self.jobs.stop()

    def stop_instance(self, name: str, with_jobs: bool = False) -> dict:
        """Interrupt only the instance, or hold it from submitting, interrupt its background jobs first, then do the usual stop."""
        if not with_jobs or self.jobs is None:
            return self._ops(name, "stop", "ops.py stop timed out")
        inst = self.instance(name)
        with self.jobs.lifecycle:           # the switch must not interleave with the whole interruption; the RPC handler only takes cv
            if not self.jobs.running:
                return self._ops(name, "stop", "ops.py stop timed out")
            self.jobs.block(inst, True)
            try:
                result_jobs = self._ops(name, "jobs", "ops.py jobs stop timed out", "stop", "--all")
                result_instance = self._ops(name, "stop", "ops.py stop timed out")
            finally:
                self.jobs.block(inst, False)
        output = "\n".join(x.get("output") or x.get("error") or "" for x in (result_instance, result_jobs)).strip()
        return {"ok": result_jobs.get("ok", False) and result_instance.get("ok", False), "output": output}

    def fresh_instance(self, name: str) -> dict:
        """Make this instance start a new conversation at its **next wake**: runs its `ops.py fresh`.

        The running turn is unaffected (it only writes a mark; ③ switches at the next wake).
        """
        return self._ops(name, "fresh", "ops.py fresh timed out")

    def _ops(self, name: str, action: str, timeout_note: str, *args) -> dict:
        inst = self.instance(name)
        ops = inst / "ops.py"
        proc, err = self._run_script(
            ops, [action, *args],
            missing=f"the instance has no ops.py: {inst}",
            timeout=30, timeout_error=timeout_note, start_error="cannot start ops.py")
        if err is not None:
            return {"ok": False, "error": err}
        return {"ok": proc.returncode == 0, "output": (proc.stdout + proc.stderr).strip()}

    # ── quota (`local/quota.json` written by the adapter, INTERFACE §5.13) ──

    def quota(self, name: str) -> dict:
        """Quota snapshot of the account this instance uses. The adapter does not report / has not reported yet → `available: false`, no error.

        Quota belongs to the **account**, not to the config block: blocks that differ only in model / effort / permissions
        (`config-manager` with Opus, `config-sonnet` with Sonnet, same `config_dir`) share one. So when its own is missing or older,
        borrow the **newest** one of the same account (`quota_account`; `from_instance` says whose). A switch clears the
        instance's own snapshot (recruit `SWITCH_STALE`), so right after one this is the only source.
        """
        inst = self.instance(name)
        adapter, config = pointer_text(inst / ADAPTER_POINTER), config_provider(inst)
        blocks = config_blocks(self.home)
        account = quota_account(adapter, config, blocks)
        best, owner = read_quota(inst), name
        for row in load_tree(self.home):
            other = row["path"]
            if other == inst or quota_account(pointer_text(other / ADAPTER_POINTER), config_provider(other),
                                              blocks) != account:
                continue
            record = read_quota(other)
            if record and (not best or record["ts"] > best["ts"]):
                best, owner = record, row["name"]
        out = {"instance": name, "adapter": adapter or None, "config": config or None,
               "available": bool(best), "from_instance": None, "source": None, "ts": None, "age": None,
               "status": None, "resets_at": None, "windows": [], "note": ""}
        if not best:
            out["note"] = (f"{adapter or 'this adapter'} has not reported quota yet (only after a turn; some adapters never report)")
            return out
        out.update({k: best[k] for k in ("source", "ts", "status", "resets_at", "windows")})
        out["age"] = max(0, int(time.time() - best["ts"]))
        out["from_instance"] = owner if owner != name else None
        out["note"] = QUOTA_STATUS_TEXT.get(best["status"] or "", best["status"] or "")
        return out

    # ── recruit / remove (runs the global dir's `recruit.py`) ──

    def recruit_options(self) -> dict:
        """What the recruit form needs: which adapters, which config blocks (only block names and their adapter tags, **no content**), who to attach under."""
        script = self.home / "recruit.py"
        adapters, error = [], None
        if not script.is_file():
            error = f"{script} not found (was the global dir set up by init?)"
        else:
            try:
                proc = subprocess.run([str(script), "--help"],
                                      capture_output=True, text=True, timeout=30)
                line = next((row for row in proc.stdout.splitlines() if ADAPTER_LIST_MARK in row), "")
                tail = line.split(ADAPTER_LIST_MARK, 1)[-1].strip()
                adapters = [h for h in re.split(r"[,\s]+", tail) if h and h != "none"]
            except (OSError, subprocess.SubprocessError) as e:
                error = f"cannot ask recruit.py: {e}"
        configs = [{"name": key, "adapter": str(value.get("adapter") or "") or None}
                   for key, value in config_blocks(self.home).items()]
        managers = [{"name": row["name"], "path": str(row["path"])}
                    for row in load_tree(self.home) if row["has_children"]]
        return {"home": str(self.home), "adapters": adapters, "configs": configs,
                "managers": managers, "roles": ["manager", "worker", "chatbot"], "error": error}

    def recruit(self, spec: dict) -> dict:
        """Recruit one: `{"path", "role", "manager"?, "name"?, "description"?, "adapter"?, "config"?}`.

        `manager` is the parent manager's name (in the tree): required for workers; managers / chatbots without it attach to the root.
        The path must be absolute: it is the **deploy dir**, and `.aaio/` is created under it.
        """
        path, role = spec.get("path"), spec.get("role")
        if not isinstance(path, str) or not Path(path).expanduser().is_absolute():
            return {"ok": False, "error": "path must be an absolute path (the deploy dir)"}
        if role not in ("manager", "worker", "chatbot"):
            return {"ok": False, "error": "role must be manager, worker or chatbot"}
        boss = spec.get("manager") or None
        if boss is not None and boss not in {row["name"] for row in load_tree(self.home) if row["has_children"]}:
            return {"ok": False, "error": f"no manager named {boss} in the tree"}
        if role == "worker" and boss is None:
            return {"ok": False, "error": "a worker needs a parent manager"}
        args = [str(Path(path).expanduser()), "--role", role, "--home", str(self.home)]
        if boss is not None:
            args += ["--group" if role in ("worker", "chatbot") else "--parent", boss]   # a chatbot under a manager uses --group
        for key in ("name", "description", "adapter", "config"):
            value = spec.get(key)
            if value not in (None, ""):
                if not isinstance(value, str) or value.startswith("-"):
                    return {"ok": False, "error": f"bad {key}"}
                args += [f"--{key}", value]
        return self._recruit(args)

    def remove(self, name: str, force: bool = False) -> dict:
        """Remove from the registry (`recruit.py --remove`): **only the registration, files untouched**; refuses with unfinished work unless `force`."""
        inst = self.instance(name)
        target = inst.parent if inst.name == INSTANCE_DIR else inst
        return self._recruit(["--remove", str(target), "--home", str(self.home)] + (["--force"] if force else []))

    def switch_config(self, name: str, config: str) -> dict:
        """Switch the instance's config block (`recruit.py --switch`): if the block declares an adapter, switch that too.

        If the instance is running, the lock is held, or validation fails, `recruit.py --switch` refuses and keeps the old config.
        """
        inst = self.instance(name)
        if not isinstance(config, str) or not config.strip() or config.strip().startswith("-"):
            raise ValueError("config must be a config block name")
        config = config.strip()
        try:
            data = tomllib.loads((self.home / CONFIG_FILE).read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as e:
            return {"ok": False, "error": f"cannot read the global {CONFIG_FILE}: {e}"}
        block = data.get(config)
        if not config.startswith("config") or not isinstance(block, dict):
            return {"ok": False, "error": f"the global {CONFIG_FILE} has no [{config}]"}
        adapter = str(block.get("adapter") or "").strip()
        target = inst.parent if inst.name == INSTANCE_DIR else inst
        args = ["--switch", str(target), "--config", config, "--home", str(self.home)]
        if adapter:
            args += ["--adapter", adapter]
        result = self._recruit(args)
        if result.get("ok"):
            self._metrics.pop(str(inst), None)
            result["config"] = config_provider(inst)
            result["adapter"] = pointer_text(inst / ADAPTER_POINTER) or None
        return result

    def _recruit(self, args: list) -> dict:
        script = self.home / "recruit.py"
        # `<home>/recruit.py` is a `/bin/sh` entry wrapper; invoke directly via its shebang, not `[sys.executable, script]`.
        proc, err = self._run_script(
            script, args,
            missing=f"{script} not found (was the global dir set up by init?)",
            timeout=60, timeout_error="recruit.py timed out", start_error="cannot start recruit.py",
            via_python=False)
        if err is not None:
            return {"ok": False, "error": err}
        output = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0:
            return {"ok": False, "error": output or f"recruit.py exited {proc.returncode}", "output": output}
        return {"ok": True, "error": None, "output": output}


# ── quota snapshot (INTERFACE §5.13) ────────────────────────────────────────

QUOTA_NAME = "local/quota.json"
ADAPTER_POINTER = "local/adapter"
CONFIG_FILE = "config.toml"
ADAPTER_LIST_MARK = "Adapters in the repository:"   # last line of `recruit.py --help`: "Adapters in the repository: a, b"
QUOTA_LABELS = {"five_hour": "5 hours", "seven_day": "7 days", "seven_day_opus": "7 days (Opus)",
                "seven_day_sonnet": "7 days (Sonnet)"}
QUOTA_STATUS_TEXT = {"allowed": "quota OK", "allowed_warning": "quota nearly used up", "rejected": "quota used up"}


def pointer_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# Config keys that do not change **whose** quota it is (model choice, effort, permissions, timeouts, where sessions go).
# Everything else in the block (config_dir, codex_home / quota_home, command, extra_args …) may point at another account.
QUOTA_FREE_KEYS = {"model", "permission_mode", "permission-mode", "thinking", "thinking_effort", "reasoning_effort",
                   "effort", "turn_timeout_minutes", "session_dir", "tool_mode", "description"}
QUOTA_PER_MODEL = {"agy"}           # adapters whose quota is per model group: the model has to match too


def config_blocks(home: Path) -> dict:
    """The `[config*]` blocks of the global config.toml (empty if unreadable)."""
    try:
        data = tomllib.loads((home / CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return {key: value for key, value in data.items() if key.startswith("config") and isinstance(value, dict)}


def quota_account(adapter: str, config: str, blocks: dict):
    """Which account's quota an instance sees: adapter + its block without `QUOTA_FREE_KEYS`.

    A block that is not in config.toml can only be compared by name.
    """
    block = blocks.get(config)
    if not isinstance(block, dict):
        return (adapter, "block", config)
    free = QUOTA_FREE_KEYS - ({"model"} if adapter in QUOTA_PER_MODEL else set())
    keep = {key: value for key, value in block.items()
            if key not in free and key != "adapter" and value not in ("", None, [], {})}   # `config_dir = ""` = the default one
    return (adapter, "account", json.dumps(keep, sort_keys=True, ensure_ascii=False, default=str))


def read_quota(inst: Path):
    """Read the instance's `local/quota.json` → a tidied copy; None if missing / broken / without ts."""
    try:
        data = json.loads((inst / QUOTA_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or _num(data.get("ts")) is None:
        return None
    windows = []
    for row in data.get("windows") or []:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        name = str(row["name"])
        windows.append({"name": name, "label": QUOTA_LABELS.get(name, name),
                        "utilization": _num(row.get("utilization")),
                        "resets_at": _num(row.get("resets_at"))})
    return {"ts": data["ts"], "source": str(data.get("source") or "") or None,
            "status": str(data.get("status") or "") or None,
            "resets_at": _num(data.get("resets_at")), "windows": windows}
