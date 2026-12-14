#!/usr/bin/env python3
"""run.py <instance dir> — plugs the OpenAI Codex CLI (`codex exec`) in as the adapter (④).

Like claude it is a **black-box adapter**: sessions, model and tools are all managed by codex itself; no tool round
trips and no logging here. It only does three things:

1. **Read from disk**: `local/config` (which global config block), `local/session` (③'s current conversation id), the wake
   text at the end of the log, `local/codex.session` (which codex thread belongs to this ③ conversation).
2. **Start one `codex exec --json`**: a new conversation is `codex exec … <wake text>`, continuing is `codex exec resume
   <thread> … <wake text>`. Runs in the **deploy directory**; the model reads the identity file itself as the wake text says (not spliced into system).
3. **Translate events for ③**: codex's JSONL (`thread.started` / `item.started` / `item.completed` /
   `turn.completed` / `turn.failed` / `error`) is translated line by line into contract events; the last line is the `result`.

codex **generates its own** thread id (unlike claude, which accepts `--session-id`), so the marker is written in two steps:
before starting, record "this ③ conversation, thread not known yet", and on `thread.started` fill in the thread id **at once**
(this adapter's form of the "record before starting"). A tick that broke off before `thread.started` is treated as a new
conversation next time — codex assigns ids itself, so nothing collides. If `resume` cannot find the thread (`no rollout
found`) and this tick emitted no event at all → try once more with a new thread.

    ./run.py <instance dir>

`AAIO_TEST_CODEX_CMD` replaces the whole `codex` command (regression tests use a fake, never the real codex).
"""
import base64
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_quota

# ── Knobs ────────────────────────────────────────────────────────────

CODEX = "codex"                     # default command; `AAIO_TEST_CODEX_CMD` overrides it (may carry arguments)
HOME_POINTER = "local/home"         # the instance's pointer to the global directory (written by recruit)
SESSION_POINTER = "local/session"   # ③'s current conversation id
SESSION_MARK = "local/codex.session"    # two lines: ③'s conversation id, codex's thread id (the second may be empty)
WORKDIR_POINTER = "local/workdir"   # points to the deploy directory: codex works here
INSTANCE_DIR = ".aaio"          # name of the instance directory in the deploy layout
CONFIG_NAME = "config.toml"         # the config file in the global directory (the blocks live here)
CONFIG_POINTER = "local/config"     # the instance's pointer to its block: one line with the block name (written by recruit)
ERR_NAME = "local/codex.err"        # a copy of codex's stderr and its warning items go here for debugging
DEFAULT_SANDBOX = "danger-full-access"  # unattended in the background, and must write outside the working directory too (outbox in .aaio/ etc.)
DEFAULT_PROMPT = "Check .aaio/inbox for new messages."
SETTLE_WAIT = 1.0                    # at the end of a turn, wait at most this many seconds for the rollout to write the last request reading

FAIL_NO_HOME = "cannot read {p} (the instance must be created by recruit)"

SESSION_LOST = ("no rollout found", "thread not found")   # the thread to resume is gone
PERMANENT_MARKS = ("invalid_request_error", "model_not_found", "unsupported model")  # resending will not help


def emit(message: dict) -> None:
    """Write one line to stdout (③ reads line by line; it must be flushed or ③ never sees it)."""
    print(json.dumps(message, ensure_ascii=False), flush=True)


def emit_event(type_: str, payload: dict) -> None:
    emit({"kind": "event", "event": {"type": type_, "payload": payload}})


# ── Paths and configuration ──────────────────────────────────────────

def global_home(inst: Path) -> Path:
    try:
        home = Path((inst / HOME_POINTER).read_text(encoding="utf-8").strip())
    except OSError:
        raise RuntimeError(FAIL_NO_HOME.format(p=HOME_POINTER)) from None
    return home


def workdir(inst: Path) -> Path:
    """codex's working directory: the deploy directory (`local/workdir` pointer, written by recruit)."""
    try:
        where = Path((inst / WORKDIR_POINTER).read_text(encoding="utf-8").strip())
    except OSError:
        where = None
    if where and where.is_dir():
        return where
    return inst.parent if inst.name == INSTANCE_DIR else inst


def load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def config_block(inst: Path, home: Path) -> dict:
    """Which global config block the instance uses: read the `local/config` pointer (one line with the block name, written by recruit); the block is in the global config.toml.

    Instances no longer have a config.toml; the block is selected only through the pointer. Each adapter interprets
    the block's shape itself (the keys this one knows are in MANIFEST.toml / README.md).
    No pointer / empty pointer means the first block.
    """
    cfg = load_toml(home / CONFIG_NAME)
    blocks = {k: v for k, v in cfg.items() if k.startswith("config") and isinstance(v, dict)}
    name = block_name(inst)
    if name:
        return blocks.get(name) or {}
    return next(iter(blocks.values()), {})


def block_name(inst: Path) -> str:
    """Block name in the `local/config` pointer; empty string if none (= first block)."""
    try:
        return (inst / CONFIG_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# ── Session and wake text ────────────────────────────────────────────

def current_session(inst: Path) -> str:
    try:
        return (inst / SESSION_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def wake_text(stream=None) -> str:
    """This turn's wake text. The runtime writes one JSON line `{"prompt": …}` on stdin and closes it (it owns the log;
    an adapter never opens `local/events.db`). Missing / unreadable → the default prompt."""
    stream = sys.stdin if stream is None else stream
    try:
        if stream is None or stream.isatty():
            return DEFAULT_PROMPT
        data = json.loads(stream.read() or "{}")
    except (OSError, ValueError):
        return DEFAULT_PROMPT
    prompt = data.get("prompt") if isinstance(data, dict) else None
    return prompt if isinstance(prompt, str) and prompt.strip() else DEFAULT_PROMPT


# ── Session marker ───────────────────────────────────────────────────

def read_mark(inst: Path) -> tuple[str, str]:
    """→ (which ③ conversation it was last started for, codex's thread id). Two empty strings if none; the thread may still be empty."""
    try:
        lines = (inst / SESSION_MARK).read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", ""
    sid = lines[0].strip() if lines else ""
    thread = lines[1].strip() if len(lines) > 1 else ""
    return sid, thread


def mark_session(inst: Path, sid: str, thread: str) -> None:
    """Record "which codex thread this ③ conversation uses" (atomic write)."""
    path = inst / SESSION_MARK
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(f"{sid}\n{thread}\n", encoding="utf-8")
    os.replace(tmp, path)


# ── The codex command ────────────────────────────────────────────────

def codex_cmd(block: dict) -> list:
    override = os.environ.get("AAIO_TEST_CODEX_CMD")
    if override:
        return shlex.split(override)
    command = block.get("command")
    return shlex.split(str(command)) if command else [CODEX]


def extra_args(block: dict) -> list:
    value = block.get("extra_args")
    return [str(a) for a in value] if isinstance(value, list) else []


def turn_cmd(block: dict, thread: str, prompt: str) -> list:
    """One headless call. Empty `thread` = new conversation; otherwise `exec resume <thread>`.

    Options are written in a shape both `exec` and `exec resume` accept: the sandbox as `-c sandbox_mode=…` (`resume` does not
    accept `-s`); the working directory comes from the process cwd (`resume` does not accept `-C`).
    """
    opts = ["--json", "--skip-git-repo-check"]
    sandbox = str(block.get("sandbox") or DEFAULT_SANDBOX)
    if sandbox == "bypass":
        opts.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        opts += ["-c", f'sandbox_mode="{sandbox}"', "-c", 'approval_policy="never"']
    if block.get("model"):
        opts += ["-m", str(block["model"])]
    if block.get("reasoning_effort"):
        opts += ["-c", f'model_reasoning_effort="{block["reasoning_effort"]}"']
    if block.get("profile"):
        opts += ["-p", str(block["profile"])]
    head = [*codex_cmd(block), "exec"] + (["resume", thread] if thread else [])
    return [*head, *opts, *extra_args(block), prompt]


def adapter_env(block: dict) -> dict:
    env = dict(os.environ)
    if block.get("codex_home"):
        env["CODEX_HOME"] = str(Path(str(block["codex_home"])).expanduser())
    return env


def quota_home(block: dict, env: dict) -> Path:
    """The plain CLI uses the effective CODEX_HOME; if a wrapper sets another directory inside the process, a read-only source may be named explicitly."""
    value = block.get("quota_home") or env.get("CODEX_HOME")
    return Path(str(value)).expanduser() if value else (Path.home() / ".codex")


# ── Translating codex's JSONL into our events ────────────────────────

def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def error_text(raw) -> str:
    """codex's error text: often a JSON string (passed on from upstream); take its message if it can be decoded."""
    text = raw.get("message") if isinstance(raw, dict) else raw
    text = str(text or "")
    try:
        inner = json.loads(text)
        msg = inner.get("error", {}).get("message") if isinstance(inner, dict) else None
        if msg:
            return f"{msg} ({inner['error'].get('type') or inner['error'].get('code') or ''})"
    except (ValueError, AttributeError, TypeError):
        pass
    return text


class Translator:
    """One JSONL line from codex → zero or more of our events, emitted straight to ③.

    Mapping (codex's `item.type` → contract):
      · `agent_message`     → an `assistant_message` with one `text` block;
      · `reasoning`         → an `assistant_message` with one `thinking` block (provider = "codex", original text base64);
      · `command_execution` → `tool_use` (name `shell`) on `item.started`, `tool_result` (output + exit code) on
                              `item.completed`;
      · `file_change` / `mcp_tool_call` / `web_search` / `todo_list` → likewise a `tool_use` + `tool_result` pair;
      · `error` (item level) → only a warning (e.g. "unknown key in config"), written to `local/codex.err`, not the log.

    codex item ids restart from `item_0` every turn and repeat across turns; the contract's `tool_use_id` must match
    within a conversation, so a per-call prefix is added. **The last reply is held back** until the usage of
    `turn.completed` can be attached. usage: normalize thread-wide `turn.completed` to the sum of this turn (as many contexts
    as model calls in it), attached to the last reply as `completion_tokens` and `total_tokens`. `prompt_tokens` (this
    request's input) is not in the stream; it is followed from codex's own rollout (`probe`): whenever a reply is
    stored and there is a new reading, it is attached; the same number only once. codex writes that reading only **after**
    a request ends, so midway through a turn the attached number is the previous request's input (one step behind); the
    last reply of the turn waits briefly for the final reading and is exact.
    """

    def __init__(self, model: str, prefix: str, on_thread=None, warn=None, probe=None, turn_totals=None):
        self.model = model or "codex"
        self.turn_totals = turn_totals
        self.probe = probe                  # (wait seconds) → new request input token count or None
        self.prefix = prefix
        self.on_thread = on_thread
        self.warn = warn
        self.thread = ""
        self.completed = False
        self.failed: str | None = None
        self.last_error = ""
        self.pending: dict | None = None
        self.started: set = set()
        self.emitted = 0

    def _emit(self, type_: str, payload: dict, wait: float = 0.0) -> None:
        if type_ == "assistant_message" and self.probe is not None:
            try:
                prompt = self.probe(wait)
            except Exception:               # the reading is only for people: a broken read must not hold up the turn
                prompt = None
            if prompt:
                payload["usage"] = {**(payload.get("usage") or {}), "prompt_tokens": prompt}
        # The probe above has just polled the rollout, including the final usage snapshot.
        usage = payload.get("usage") or {}
        if wait and self.turn_totals and "total_tokens" in usage:
            outputs = usage["completion_tokens"]
            inputs, outputs = self.turn_totals(usage["total_tokens"] - outputs, outputs)
            usage.update(completion_tokens=outputs, total_tokens=inputs + outputs)
        self.emitted += 1
        emit_event(type_, payload)

    def _flush_pending(self) -> None:
        if self.pending is not None:
            self._emit("assistant_message", self.pending)
            self.pending = None

    def _say(self, block: dict) -> None:
        """A reply: first store the one held back (order), then hold the new one until usage arrives."""
        self._flush_pending()
        self.pending = {"blocks": [block]}

    def _tid(self, item: dict) -> str:
        return f"{self.prefix}-{item.get('id') or 'item'}"

    def feed(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "thread.started":
            self.thread = str(ev.get("thread_id") or "")
            if self.thread and self.on_thread:
                self.on_thread(self.thread)
        elif kind == "item.started":
            item = ev.get("item") or {}
            call = self._call(item)
            if call:
                self._flush_pending()
                self._emit("assistant_message", {"blocks": [call]})
                self.started.add(item.get("id"))
        elif kind == "item.completed":
            self._completed(ev.get("item") or {})
        elif kind == "turn.completed":
            self.completed = True
            self._settle(ev.get("usage"))
        elif kind == "turn.failed":
            self.failed = error_text(ev.get("error")) or self.last_error or "turn.failed"
        elif kind == "error":
            self.last_error = error_text(ev)

    def _call(self, item: dict) -> dict | None:
        """An "action" item → a `tool_use` block; None if it is not an action."""
        t = item.get("type")
        if t == "command_execution":
            name, args = "shell", {"command": item.get("command") or ""}
        elif t == "file_change":
            name, args = "apply_patch", {"changes": item.get("changes") or []}
        elif t == "mcp_tool_call":
            name = f"mcp:{item.get('server') or '?'}.{item.get('tool') or '?'}"
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        elif t == "web_search":
            name, args = "web_search", {"query": item.get("query") or ""}
        elif t == "todo_list":
            name, args = "update_plan", {"items": item.get("items") or []}
        else:
            return None
        return {"kind": "tool_use", "id": self._tid(item), "name": name, "input": args}

    def _completed(self, item: dict) -> None:
        t = item.get("type")
        if t == "agent_message":
            if (item.get("text") or "").strip():
                self._say({"kind": "text", "text": item["text"]})
            return
        if t == "reasoning":
            text = item.get("text") or ""
            if text.strip():
                self._say({"kind": "thinking", "provider": "codex", "model": self.model,
                           "opaque_b64": base64.b64encode(text.encode("utf-8")).decode("ascii")})
            return
        if t == "error":
            if self.warn:
                self.warn(str(item.get("message") or ""))
            return
        call = self._call(item)
        if call is None:
            return
        if item.get("id") not in self.started:      # no started seen (some types only send completed)
            self._flush_pending()
            self._emit("assistant_message", {"blocks": [call]})
        self._flush_pending()
        self._emit("tool_result", self._result(item, call))

    def _result(self, item: dict, call: dict) -> dict:
        t = item.get("type")
        status = str(item.get("status") or "")
        failed = status in ("failed", "declined")
        out = {"tool_use_id": call["id"], "name": call["name"], "is_error": failed, "inline": ""}
        if t == "command_execution":
            code = item.get("exit_code")
            out["inline"] = str(item.get("aggregated_output") or "") or "(no output)"
            out["exit"] = code if isinstance(code, int) and not isinstance(code, bool) else None
            out["is_error"] = failed or (isinstance(out["exit"], int) and out["exit"] != 0)
        elif t == "mcp_tool_call":
            result, error = _strip_media(item.get("result")), item.get("error")
            out["inline"] = json.dumps(error if error else result, ensure_ascii=False) if (error or result) else status
            out["is_error"] = failed or bool(error)
        else:
            out["inline"] = status or "completed"
        return out

    def _settle(self, raw) -> None:
        if self.pending is None:
            return
        spent_in, spent_out = _int((raw or {}).get("input_tokens")), _int((raw or {}).get("output_tokens"))
        if spent_in or spent_out:
            self.pending["usage"] = {"completion_tokens": spent_out, "total_tokens": spent_in + spent_out}
        self._emit("assistant_message", self.pending, wait=SETTLE_WAIT)
        self.pending = None

    def flush(self) -> None:
        """Fallback: exited without `turn.completed` (crashed / killed); the held reply is stored without usage."""
        self._flush_pending()

    def outcome(self, code: int, note: str) -> tuple:
        """→ (ok, error)."""
        if self.failed is not None:
            return False, {"class": classify(self.failed), "message": self.failed[:500]}
        if self.completed:
            return True, None
        detail = self.last_error or tail(note) or f"exit code {code}"
        return False, {"class": classify(detail), "message": f"codex gave no result: {detail}"[:500]}


def _strip_media(result):
    """Image / audio blocks in MCP results (base64 `data`) become a one-line note before entering the log: 20 minutes of
    audio is nearly 10 MB, and recording it as is would swamp the log and the observer. The model still gets the original; this is only bookkeeping."""
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        return result
    blocks = []
    for block in result["content"]:
        if isinstance(block, dict) and block.get("type") in ("image", "audio") and isinstance(block.get("data"), str):
            size = len(block["data"]) * 3 // 4
            block = {**block, "data": f"<{block['type']} raw data, about {size} bytes, omitted from the log>"}
        blocks.append(block)
    return {**result, "content": blocks}


def classify(text: str) -> str:
    low = text.lower()
    return "permanent" if any(m in low for m in PERMANENT_MARKS) else "transient"


def tail(text: str, limit: int = 400) -> str:
    lines = [l for l in (text or "").strip().splitlines() if l.strip()
             and not l.startswith("Reading additional input from stdin")]
    return "\n".join(lines)[-limit:]


# ── One call ─────────────────────────────────────────────────────────

def turn(inst: Path, block: dict, sid: str, thread: str, prompt: str) -> tuple[int, Translator, str]:
    """Start codex once and translate its JSONL into events. → (exit code, translator, this call's stderr)."""
    (inst / "local").mkdir(exist_ok=True)
    err_path = inst / ERR_NAME

    def on_thread(tid: str) -> None:
        mark_session(inst, sid, tid)            # record the thread id as soon as it is seen

    with open(err_path, "ab") as err:
        def warn(text: str) -> None:
            err.write(f"[codex warning] {text}\n".encode("utf-8"))

        start = err.tell()
        env = adapter_env(block)
        cwd = workdir(inst)
        argv = turn_cmd(block, thread, prompt)
        started_at = time.time()
        inputs = codex_quota.RequestInputs(cwd / quota_home(block, env), started_at,
                                           lambda: translator.thread or thread)
        translator = Translator(str(block.get("model") or ""), f"cx{time.time_ns() // 1_000_000:x}",
                                on_thread, warn, probe=inputs.take, turn_totals=inputs.turn_totals)
        proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=err)
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    translator.feed(ev)
            proc.wait()
        finally:
            if proc.poll() is None:     # we were interrupted (③ kills the process group): take codex down with us
                proc.kill()
                proc.wait()
    # Relative paths are resolved like the Codex process does, from its cwd; a wrapper may name a separate read-only directory.
    try:
        codex_quota.refresh(inst, cwd / quota_home(block, env), translator.thread or thread, started_at)
    except (OSError, ValueError, RuntimeError):
        pass
    with open(err_path, "rb") as err:
        err.seek(start)
        note = err.read().decode("utf-8", "replace")
    return proc.returncode, translator, note


def session_lost(error: dict | None, note: str) -> bool:
    blob = f"{note}\n{(error or {}).get('message', '')}".lower()
    return any(mark in blob for mark in SESSION_LOST)


# ── Usage limits: recognize them, read the reset time, leave ③ a note ──

HOLD = "local/hold"                 # the note for ③: `{"until": timestamp, "reason": "…"}` (read by ③'s read_hold)
LIMIT_MARGIN_SECONDS = 120          # wait this much longer after the reset before trying
LIMIT_TEXT_MAX_HOURS = 24           # a clock time read from the error text further away than this is not trusted
LIMIT_RE = re.compile(r"\blimit\b", re.I)
TRY_AGAIN_AT_RE = re.compile(r"try\s+again\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b", re.I)
TRY_AGAIN_IN_RE = re.compile(r"try\s+again\s+in\s+(\d+)\s*(minute|min|hour|hr|day)s?\b", re.I)
LIMIT_LABELS = {"five_hour": "5 hours", "seven_day": "7 days"}
LIMIT_TEXT = "codex usage limit ({label}): resets at {at}; work continues automatically then. This is not a wrong approach."


def quota_reset(inst: Path, now: float) -> tuple[float, str]:
    """Find in `local/quota.json` the windows already used up (utilization >= 1) and not yet expired; take the one that resets last."""
    try:
        data = json.loads((inst / codex_quota.QUOTA_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0, ""
    if not isinstance(data, dict):
        return 0.0, ""
    full = {}
    for w in data.get("windows") or []:
        if not isinstance(w, dict):
            continue
        used = codex_quota.finite(w.get("utilization"))
        reset = codex_quota.finite(w.get("resets_at"))
        name = str(w.get("name") or "")
        if used is not None and used >= 1.0 and reset is not None and reset > now:
            full[name] = reset
    if not full:
        return 0.0, ""
    name = max(full, key=full.get)
    return full[name], name


def reset_from_text(detail: str, now: float) -> float:
    """Read the reset time from codex's error text (e.g. `try again at 8:24 PM` or `try again in 30 minutes`)."""
    text = detail or ""
    m = TRY_AGAIN_AT_RE.search(text)
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
        if 1 <= hour <= 12 and minute <= 59:
            hour = hour % 12 + (12 if ampm == "pm" else 0)
            local_now = datetime.datetime.fromtimestamp(now).astimezone()
            reset = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if reset <= local_now:
                reset += datetime.timedelta(days=1)
            stamp = reset.timestamp()
            if now < stamp <= now + LIMIT_TEXT_MAX_HOURS * 3600:
                return stamp
    m = TRY_AGAIN_IN_RE.search(text)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        mult = 60 if unit.startswith("min") else (3600 if unit.startswith("h") else 86400)
        if 0 < amount * mult <= 7 * 86400:
            return now + amount * mult
    return 0.0


def usage_limit(inst: Path, detail: str, now: float) -> tuple[bool, float, str]:
    """Did this failure hit a usage limit → `(hit or not, reset timestamp or 0, which window)`."""
    if not LIMIT_RE.search(detail or ""):
        return False, 0.0, ""
    until, window = quota_reset(inst, now)
    if until > now:
        return True, until, window
    return True, reset_from_text(detail, now), ""


def note_limit(inst: Path, error: dict | None, now: float | None = None) -> dict | None:
    """A failure that is a usage limit with a readable reset time: leave a note (`local/hold`) and replace the error text with plain words."""
    now = time.time() if now is None else now
    hit, until, window = usage_limit(inst, (error or {}).get("message", ""), now)
    if not hit or until <= now:
        return error                        # not a limit, or no readable time: treat as an ordinary error
    until += LIMIT_MARGIN_SECONDS
    label = LIMIT_LABELS.get(window, window or "unknown window")
    at = time.strftime("%m-%d %H:%M", time.localtime(until))
    tmp = inst / (HOLD + ".tmp")
    try:
        tmp.write_text(json.dumps({"until": until, "reason": f"codex usage limit ({label})"},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, inst / HOLD)
    except OSError:
        return error
    return {"class": "transient", "message": LIMIT_TEXT.format(label=label, at=at)}


def run(inst: Path) -> dict:
    home = global_home(inst)
    block = config_block(inst, home)
    sid = current_session(inst)
    prompt = wake_text()
    mark_sid, mark_thread = read_mark(inst)
    thread = mark_thread if (mark_thread and mark_sid == sid) else ""
    if not thread:
        mark_session(inst, sid, "")     # record before starting: this ③ conversation, thread not known yet

    code, translator, note = turn(inst, block, sid, thread, prompt)
    ok, error = translator.outcome(code, note)
    if not ok and thread and not translator.emitted and session_lost(error, note):
        # The thread to resume is gone: try once more with a new one (only if this tick emitted no event at all)
        mark_session(inst, sid, "")
        code, translator, note = turn(inst, block, sid, "", prompt)
        ok, error = translator.outcome(code, note)

    translator.flush()
    if ok:
        return {"ok": True}
    return {"ok": False, "error": note_limit(inst, error)}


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
    try:
        result = run(inst)
    except RuntimeError as e:
        result = {"ok": False, "error": {"class": "permanent", "message": str(e)}}
    except Exception as e:      # any surprise must still give a result, so ③ is not left waiting
        result = {"ok": False, "error": {"class": "transient",
                                         "message": f"codex adapter internal error: {type(e).__name__}: {e}"}}
    emit({"kind": "result", **result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
