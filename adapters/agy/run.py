#!/usr/bin/env python3
"""run.py <instance dir> — plugs the Google Antigravity CLI (`agy -p`) in as the adapter (④).

Like claude / codex it is a **black-box adapter**: sessions, model and tools are all managed by agy itself; no tool round
trips and no logging here. It only does three things:

1. **Read from disk**: `local/config` (which global config block), `local/session` (③'s current conversation id), the wake
   text at the end of the log, `local/agy.session` (which agy conversation belongs to this ③ conversation).
2. **Start one `agy -p <wake text> --output-format stream-json`**: to continue, add `--conversation <id>`.
   Runs in the **deploy directory**; the model reads the identity file itself as the wake text says (not spliced into system).
3. **Translate events for ③**: agy's NDJSON (`init` / `step_update` / `result`) is translated line by line into contract events; the last line is the `result`.

agy **assigns its own** conversation id (given in `init`), so like codex the marker is written in two steps: before
starting, record "this ③ conversation, conversation not known yet", and fill it in **at once** on `init`. If agy
cannot find the id given with `--conversation`, it only warns on stderr and starts a new one — the new id is recorded from `init` as usual, no retry needed.

    ./run.py <instance dir>

`AAIO_TEST_AGY_CMD` replaces the whole `agy` command (regression tests use a fake, never the real agy).
"""
import calendar
import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from pathlib import Path

# ── Knobs ────────────────────────────────────────────────────────────

AGY = "agy"                         # default command; `AAIO_TEST_AGY_CMD` overrides it (may carry arguments)
HOME_POINTER = "local/home"         # the instance's pointer to the global directory (written by recruit)
SESSION_POINTER = "local/session"   # ③'s current conversation id
SESSION_MARK = "local/agy.session"  # two lines: ③'s conversation id, agy's conversation id (the second may be empty)
WORKDIR_POINTER = "local/workdir"   # points to the deploy directory: agy works here
INSTANCE_DIR = ".aaio"          # name of the instance directory in the deploy layout
CONFIG_NAME = "config.toml"         # the config file in the global directory (the blocks live here)
CONFIG_POINTER = "local/config"     # the instance's pointer to its block: one line with the block name (written by recruit)
ERR_NAME = "local/agy.err"          # a copy of agy's stderr goes here for debugging
DEFAULT_PROMPT = "Check .aaio/inbox for new messages."

FAIL_NO_HOME = "cannot read {p} (the instance must be created by recruit)"

# Errors that resending cannot fix (configuration / login); everything else is transient
PERMANENT_MARKS = ("invalid model selection", "not recognized as a known model", "unknown flag",
                   "not logged in", "please log in", "unauthenticated", "permission_denied")
EXIT_RE = re.compile(r"Command exited with code (-?\d+)")
READ_TOOLS = ("read_file", "view_file")          # agy's file-reading tools: stream-json only reports "lines and bytes"
WHOLE_READ_KEYS = {"Path", "AbsolutePath", "FilePath", "File"}   # only a path = the whole file is read
INBOX_COPY_MAX = 1024 * 1024        # at most this many bytes per letter when adding the body

# Quota (INTERFACE §5.13 / §5.6): after each turn, `agy -p /usage` is checked once (no model call, about 2 s)
QUOTA_NAME = "local/quota.json"
HOLD_NAME = "local/hold"
USAGE_TIMEOUT = 30                  # longest wait for the quota check, seconds; if it fails, never mind
AGY_SETTINGS = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"   # what agy uses when no model is configured
WINDOW_NAMES = {"5h": "five_hour", "weekly": "seven_day"}
WARN_REMAINING = 0.1                # less than this left counts as "almost used up"
HOLD_MARGIN = 60                    # extra seconds to wait after the reset time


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
    """agy's working directory: the deploy directory (`local/workdir` pointer, written by recruit)."""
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
    """→ (which ③ conversation it was last started for, agy's conversation id). Two empty strings if none."""
    try:
        lines = (inst / SESSION_MARK).read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", ""
    sid = lines[0].strip() if lines else ""
    conv = lines[1].strip() if len(lines) > 1 else ""
    return sid, conv


def mark_session(inst: Path, sid: str, conv: str) -> None:
    """Record "which agy conversation this ③ conversation uses" (atomic write)."""
    path = inst / SESSION_MARK
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(f"{sid}\n{conv}\n", encoding="utf-8")
    os.replace(tmp, path)


# ── The agy command ──────────────────────────────────────────────────

def agy_cmd(block: dict) -> list:
    override = os.environ.get("AAIO_TEST_AGY_CMD")
    if override:
        return shlex.split(override)
    command = block.get("command")
    return shlex.split(str(command)) if command else [AGY]


def extra_args(block: dict) -> list:
    value = block.get("extra_args")
    return [str(a) for a in value] if isinstance(value, list) else []


def turn_cmd(block: dict, conv: str, prompt: str) -> list:
    """One headless call. Empty `conv` = new conversation; otherwise continue with `--conversation <id>`.

    Unattended in the background with nobody to approve: `--dangerously-skip-permissions` by default; only with
    `permissions = "ask"` in the block is it left out (agy then hangs or is refused on tools needing approval — only for read-only setups like `mode = "plan"`).
    """
    opts = ["--output-format", "stream-json"]
    if str(block.get("permissions") or "skip") != "ask":
        opts.append("--dangerously-skip-permissions")
    if conv:
        opts += ["--conversation", conv]
    for key in ("model", "effort", "mode"):
        if block.get(key):
            opts += [f"--{key}", str(block[key])]
    if block.get("sandbox") is True:
        opts.append("--sandbox")
    return [*agy_cmd(block), *opts, *extra_args(block), "-p", prompt]


# ── Translating agy's NDJSON into our events ─────────────────────────

def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def usage_of(raw) -> dict | None:
    """Each agy `agent_response` step reports the reading of **this one request**: `input_tokens` excludes cache hits,
    `cache_read_tokens` is separate — their sum is this request's input (context)."""
    if not isinstance(raw, dict):
        return None
    prompt = _int(raw.get("input_tokens")) + _int(raw.get("cache_read_tokens"))
    out = _int(raw.get("output_tokens"))
    if not (prompt or out):
        return None
    return {"prompt_tokens": prompt, "completion_tokens": out, "total_tokens": prompt + out}


class Translator:
    """One NDJSON line from agy → zero or more of our events, emitted straight to ③.

    agy's events (`--output-format stream-json`):
      · `init`: carries `conversation_id` — recorded in the marker at once;
      · `step_update`: progress of one step (`step_index`), `state` is ACTIVE / DONE / ERROR:
          - `agent_response`: one model reply, text arriving in `text_delta` pieces, the DONE one with this request's usage
            → collected into one `assistant_message` (`text` block + usage); replies without text (only starting tools) are not emitted;
          - `tool`: `tool_use` on ACTIVE (name `tool_name`, input `tool_info.parameters`),
            `tool_result` on DONE / ERROR (`tool_info.output` or `tool_info.error.message`;
            for `run_command`, "Command exited with code N" in the output fills `exit`);
          - others (`user_input`, `system_message`…) are not emitted;
      · `result`: `status` = SUCCESS is success, otherwise failure (`error` explains).
    agy's stream-json has no thinking text (only `thinking_tokens`), so no `thinking` blocks are emitted.
    Step numbers keep counting up from where the conversation continues, but a per-call prefix is added to `tool_use_id` to be safe.
    """

    def __init__(self, prefix: str, on_conv=None, inbox: Path | None = None, cwd: Path | None = None):
        self.prefix = prefix
        self.inbox = inbox
        self.cwd = cwd
        self.on_conv = on_conv
        self.conv = ""
        self.completed = False
        self.failed: str | None = None
        self.texts: dict = {}           # step_index → collected text
        self.started: set = set()       # step_index values with a tool_use emitted
        self.names: dict = {}           # step_index → emitted tool_use name (keeps tool_result paired cleanly)
        self.closed: set = set()        # step_index values already finished (text / tool_result emitted)
        self.emitted = 0
        self.carry: dict | None = None  # usage of a reply without text: attached to the call right after it

    def _emit(self, type_: str, payload: dict) -> None:
        self.emitted += 1
        emit_event(type_, payload)

    def _tid(self, step) -> str:
        return f"{self.prefix}-s{step}"

    def feed(self, ev: dict) -> None:
        kind = ev.get("event")
        if kind == "init":
            conv = str(ev.get("conversation_id") or "")
            if conv and conv != self.conv:
                self.conv = conv
                if self.on_conv:
                    self.on_conv(conv)
        elif kind == "step_update":
            self._step(ev.get("step_update") or {})
        elif kind == "result":
            res = ev.get("result") or {}
            self.flush()
            if str(res.get("status") or "").upper() == "SUCCESS":
                self.completed = True
            else:
                self.failed = str(res.get("error") or res.get("status") or "agy reported a failure")

    def _step(self, st: dict) -> None:
        idx = st.get("step_index")
        stype = st.get("step_type")
        state = str(st.get("state") or "").upper()
        if idx in self.closed:
            return
        if stype == "agent_response":
            if st.get("text_delta"):
                self.texts[idx] = self.texts.get(idx, "") + str(st["text_delta"])
            if state in ("DONE", "ERROR"):
                self._say(idx, usage_of(st.get("usage")))
        elif stype == "tool" or stype == "subagent" or isinstance(st.get("subagent_info"), dict):
            info = st.get("tool_info") if isinstance(st.get("tool_info"), dict) else {}
            sub = st.get("subagent_info") if isinstance(st.get("subagent_info"), dict) else None
            is_sub = stype == "subagent" or sub is not None
            if idx not in self.started:
                self._flush_texts()
                default_name = "subagent" if is_sub else "tool"
                name = str(st.get("tool_name") or info.get("name") or default_name)
                self.names[idx] = name
                params = self._subagent_input(sub or {}, info) if is_sub else (
                    info.get("parameters") if isinstance(info.get("parameters"), dict) else {})
                payload = {"blocks": [{
                    "kind": "tool_use", "id": self._tid(idx), "name": name, "input": params}]}
                if self.carry:
                    payload["usage"], self.carry = self.carry, None
                self._emit("assistant_message", payload)
                self.started.add(idx)
            if state in ("DONE", "ERROR"):
                self.closed.add(idx)
                res = self._subagent_result(st, sub or {}, info, state) if is_sub else self._result(st, info, state)
                self._emit("tool_result", res)

    def _say(self, idx, usage: dict | None) -> None:
        """Finish one reply: text + this request's usage stored as one event.

        Replies that only start tools and say nothing carry usage too — it used to be dropped with them, so a tool-heavy
        turn recorded only a fraction of its tokens and the context anchor rarely updated. Without text, the usage goes on the call right after it.
        """
        self.closed.add(idx)
        text = self.texts.pop(idx, "")
        if not text.strip():
            self.carry = usage or self.carry
            return
        payload = {"blocks": [{"kind": "text", "text": text.rstrip("\n")}]}
        if usage:
            payload["usage"] = usage
        self.carry = None
        self._emit("assistant_message", payload)

    def _flush_texts(self) -> None:
        """Fallback: replies not yet DONE (interrupted / odd order) are stored by step number first, without usage."""
        for idx in sorted(self.texts, key=lambda k: (not isinstance(k, int), k if isinstance(k, int) else 0)):
            text = self.texts[idx]
            self.closed.add(idx)
            if text.strip():
                self._emit("assistant_message", {"blocks": [{"kind": "text", "text": text.rstrip("\n")}]})
        self.texts.clear()

    def _subagent_input(self, sub: dict, info: dict) -> dict:
        params = dict(info["parameters"]) if isinstance(info.get("parameters"), dict) else {}
        role = str(sub.get("role") or params.get("Role") or "").strip()
        tname = str(sub.get("type_name") or params.get("TypeName") or "").strip()
        desc = f"{role} ({tname})" if (role and tname) else (role or tname)
        if desc and "description" not in params:
            params["description"] = desc
        for src, dst in (("type_name", "type_name"), ("role", "role"), ("initial_prompt", "prompt"),
                         ("conversation_id", "conversation_id"), ("log_uri", "log_uri"),
                         ("workspace_uris", "workspace_uris")):
            val = sub.get(src)
            if val and dst not in params:
                params[dst] = str(val).removeprefix("file://") if src == "log_uri" else val
        return params

    def _subagent_result(self, st: dict, sub: dict, info: dict, state: str) -> dict:
        idx = st.get("step_index")
        name = self.names.get(idx) or str(st.get("tool_name") or info.get("name") or "subagent")
        out = {"tool_use_id": self._tid(idx), "name": name, "is_error": state == "ERROR", "inline": ""}
        err = info.get("error")
        if isinstance(err, dict) and err.get("message"):
            out["inline"] = str(err["message"])
            out["is_error"] = True
            return out
        if isinstance(err, str) and err:
            out["inline"] = err
            out["is_error"] = True
            return out
        lines = []
        role = str(sub.get("role") or "").strip()
        tname = str(sub.get("type_name") or "").strip()
        label = f"{role} ({tname})" if (role and tname) else (role or tname)
        head = [label] if label else []
        head.append("error" if state == "ERROR" else "started")
        dur = st.get("duration_seconds")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > 0:
            head.append(f"{dur:.1f}s" if dur < 10 else f"{int(round(dur))}s")
        lines.append(" · ".join(head))
        if sub.get("conversation_id"):
            lines.append(f"conversation_id: {sub['conversation_id']}")
        if sub.get("log_uri"):
            lines.append(f"log: {str(sub['log_uri']).removeprefix('file://')}")
        if info.get("output"):
            lines.append(str(info["output"]))
        out["inline"] = "\n".join(lines)
        return out

    def _result(self, st: dict, info: dict, state: str) -> dict:
        idx = st.get("step_index")
        name = self.names.get(idx) or str(st.get("tool_name") or info.get("name") or "tool")
        out = {"tool_use_id": self._tid(idx), "name": name,
               "is_error": state == "ERROR", "inline": ""}
        err = info.get("error")
        if isinstance(err, dict) and err.get("message"):
            out["inline"] = str(err["message"])
            out["is_error"] = True
        elif isinstance(err, str) and err:
            out["inline"] = err
            out["is_error"] = True
        else:
            out["inline"] = str(info.get("output") or "") or ("error" if state == "ERROR" else "completed")
        if name == "run_command":
            out["inline"] = out["inline"].replace("\r\n", "\n")     # agy runs commands in a pty
        elif name in READ_TOOLS and not out["is_error"]:
            out["inline"] = self._with_inbox_text(out["inline"], info.get("parameters"))
        m = EXIT_RE.search(out["inline"]) if name == "run_command" else None
        if m:
            out["exit"] = int(m.group(1))
            out["is_error"] = out["is_error"] or out["exit"] != 0
        return out

    def _with_inbox_text(self, inline: str, params) -> str:
        """agy's `read_file` only reports "5 lines, 54 bytes" in the stream; the text the model saw is not there. When it reads a
        letter in this instance's `inbox/` in full (the only parameter is the path), the file's current text is appended — ③'s
        auto-archiving recognizes "read" by the original text in tool results; without it, it never would and would re-wake every tick. Other files are not added."""
        if self.inbox is None or not isinstance(params, dict) or not params:
            return inline
        if not set(params) <= WHOLE_READ_KEYS:
            return inline
        raw = next((str(params[k]) for k in WHOLE_READ_KEYS if params.get(k)), "")
        if not raw:
            return inline
        path = Path(raw.removeprefix("file://")).expanduser()
        if not path.is_absolute() and self.cwd is not None:
            path = self.cwd / path
        try:
            path = path.resolve()
            inbox = self.inbox.resolve()
            if inbox not in path.parents or not path.is_file():
                return inline
            with open(path, "rb") as f:
                body = f.read(INBOX_COPY_MAX)
        except OSError:
            return inline
        return f"{inline}\n{body.decode('utf-8', 'replace')}"

    def flush(self) -> None:
        self._flush_texts()

    def outcome(self, code: int, note: str) -> tuple:
        """→ (ok, error)."""
        if self.failed is not None:
            return False, {"class": classify(self.failed), "message": self.failed[:500]}
        if self.completed:
            return True, None
        detail = tail(note) or f"exit code {code}"
        return False, {"class": classify(detail), "message": f"agy gave no result: {detail}"[:500]}


def classify(text: str) -> str:
    low = text.lower()
    return "permanent" if any(m in low for m in PERMANENT_MARKS) else "transient"


def tail(text: str, limit: int = 400) -> str:
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    return "\n".join(lines)[-limit:]


# ── Quota snapshot and usage limits ──────────────────────────────────

def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def current_model(block: dict) -> str:
    """Which model this turn uses: the block's `model`, otherwise the default in agy's own settings.json."""
    if block.get("model"):
        return str(block["model"])
    try:
        return str(json.loads(AGY_SETTINGS.read_text(encoding="utf-8")).get("model") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def pick_group(groups: list, model: str) -> dict | None:
    """Quotas are per group (models in a group share one). The group description says "Models within this group: A, B": a model
    id or display name (`gemini-3.8-flash-medium` / `Gemini 3.8 Flash (Medium)`) that, with punctuation removed, starts with a member is in it."""
    want = _squash(model)
    if not want:
        return None
    for group in groups:
        listed = str(group.get("description") or "").split(":", 1)[-1]
        if any((m := _squash(name)) and want.startswith(m) for name in listed.split(",")):
            return group
    return None


def _epoch(text) -> int | None:
    try:
        return calendar.timegm(time.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return None


def quota_record(data: dict, model: str, now: float) -> dict | None:
    """`command.data` of `/usage` → the shape of `local/quota.json`. If the model's group is recognized only that group is written
    (windows `five_hour` / `seven_day`); otherwise every group is written, with the group name prefixed to the window name."""
    groups = [g for g in (data.get("groups") or []) if isinstance(g, dict)]
    if not groups:
        return None
    mine = pick_group(groups, model)
    rows, lowest = [], None
    for group in ([mine] if mine else groups):
        for b in group.get("buckets") or []:
            if not isinstance(b, dict) or not isinstance(b.get("remaining_fraction"), (int, float)):
                continue
            left = max(0.0, min(1.0, float(b["remaining_fraction"])))
            name = WINDOW_NAMES.get(str(b.get("window")), str(b.get("window") or b.get("id") or "?"))
            if not mine:
                name = f"{group.get('name') or '?'} · {name}"
            row = {"name": name, "utilization": round(1 - left, 4), "resets_at": _epoch(b.get("reset_time"))}
            rows.append(row)
            if (lowest is None or left < lowest[0]
                    or (left == lowest[0] and (row["resets_at"] or 0) > (lowest[1]["resets_at"] or 0))):
                lowest = (left, row)
    if not rows:
        return None
    left, row = lowest
    status = "rejected" if left <= 0 else "allowed_warning" if left < WARN_REMAINING else "allowed"
    return {"ts": int(now), "source": "agy", "status": status, "model": model or None,
            "group": (mine or {}).get("name"), "resets_at": row["resets_at"] if status != "allowed" else None,
            "windows": rows}


def fetch_usage(block: dict) -> dict | None:
    """`agy -p /usage --output-format stream-json` → the data of `command_result`; None on any error."""
    argv = [*agy_cmd(block), "--output-format", "stream-json", "-p", "/usage"]
    try:
        out = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=USAGE_TIMEOUT).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for raw in out.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event") == "command_result":
            data = (ev.get("command") or {}).get("data")
            return data if isinstance(data, dict) else None
    return None


def _write(path: Path, data: dict) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def refresh_quota(inst: Path, block: dict, ok: bool, error: dict | None) -> dict | None:
    """After each turn, check the quota once and write `local/quota.json` (leave the old one if the check fails). If this turn
    failed and that group's quota is used up: leave a note in `local/hold` until the reset time and replace the error text with plain words. → the changed error (or as is)."""
    now = time.time()
    data = fetch_usage(block)
    record = quota_record(data, current_model(block), now) if data else None
    if record is None:
        return error
    try:
        _write(inst / QUOTA_NAME, record)
    except OSError:
        pass
    until = record.get("resets_at")
    if ok or not record.get("group") or record["status"] != "rejected" or not until or until <= now:
        return error
    until += HOLD_MARGIN
    at = time.strftime("%m-%d %H:%M", time.localtime(until))
    reason = f"agy quota used up ({record.get('group') or 'current model'}), resets at {at}"
    try:
        _write(inst / HOLD_NAME, {"until": until, "reason": reason})
    except OSError:
        return error
    old = (error or {}).get("message", "")
    return {"class": "transient", "message": f"{reason}; original error: {old}"[:500]}


# ── One call ─────────────────────────────────────────────────────────

def turn(inst: Path, block: dict, sid: str, conv: str, prompt: str) -> tuple[int, Translator, str]:
    """Start agy once and translate its NDJSON into events. → (exit code, translator, this call's stderr)."""
    (inst / "local").mkdir(exist_ok=True)
    err_path = inst / ERR_NAME

    def on_conv(cid: str) -> None:
        mark_session(inst, sid, cid)            # record the conversation id as soon as it is seen

    with open(err_path, "ab") as err:
        cwd = workdir(inst)
        translator = Translator(f"ag{time.time_ns() // 1_000_000:x}", on_conv, inst / "inbox", cwd)
        start = err.tell()
        argv = turn_cmd(block, conv, prompt)
        proc = subprocess.Popen(argv, cwd=str(cwd), env=dict(os.environ),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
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
            if proc.poll() is None:     # we were interrupted (③ kills the process group): take agy down with us
                proc.kill()
                proc.wait()
    with open(err_path, "rb") as err:
        err.seek(start)
        note = err.read().decode("utf-8", "replace")
    return proc.returncode, translator, note


def run(inst: Path) -> dict:
    home = global_home(inst)
    block = config_block(inst, home)
    sid = current_session(inst)
    prompt = wake_text()
    mark_sid, mark_conv = read_mark(inst)
    conv = mark_conv if (mark_conv and mark_sid == sid) else ""
    if not conv:
        mark_session(inst, sid, "")     # record before starting: this ③ conversation, conversation not known yet

    code, translator, note = turn(inst, block, sid, conv, prompt)
    translator.flush()
    ok, error = translator.outcome(code, note)
    error = refresh_quota(inst, block, ok, error)
    if ok:
        return {"ok": True}
    return {"ok": False, "error": error}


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
                                         "message": f"agy adapter internal error: {type(e).__name__}: {e}"}}
    emit({"kind": "result", **result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
