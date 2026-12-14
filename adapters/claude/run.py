#!/usr/bin/env python3
"""run.py <instance dir> — plugs Claude Code in as the adapter (④).

It is a **black-box adapter**: sessions, model and tools are all managed by claude itself; no tool round trips and
no logging here. It only does three things:

1. **Read from disk**: `IDENTITY.md` (how to work; the model reads it itself), `local/config` (pointer to the global config
   block), `local/session` (③'s current conversation id → used as claude's session id), the wake message at the end of the log.
2. **Start one `claude -p`**: the wake text ③ wrote is the prompt (the model reads identity itself as it says; not spliced
   into system). claude runs in the **deploy directory** (`local/workdir`).
3. **Translate events for ③**: claude's `--output-format stream-json` is translated line by line into our contract events
   (`assistant_message` / `tool_result`) and printed to stdout; the last line is the `result`.

    {"kind": "event",  "event": {"type": "assistant_message", "payload": {"blocks": [ … ]}}}
    {"kind": "result", "ok": true}
    {"kind": "result", "ok": false, "error": {"class": …, "message": …}}

**Only ③ writes the log**: this only prints "events to record" to stdout. **The tools are claude's own**: within a
turn it runs the whole "model → tool → model" loop and then exits — ③ only waits for it to finish and records what it said,
without guessing how far it got internally or whether its tools are set up.

    ./run.py <instance dir>

`AAIO_TEST_CLAUDE_CMD` replaces the whole `claude` command (regression tests use a fake, never the real claude).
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
import uuid
from pathlib import Path

# ── Knobs ────────────────────────────────────────────────────────────

CLAUDE = "claude"                   # default command; `AAIO_TEST_CLAUDE_CMD` overrides it (may carry arguments)
HOME_POINTER = "local/home"         # the instance's pointer to the global directory (written by recruit)
SESSION_POINTER = "local/session"   # ③'s current conversation id
SESSION_MARK = "local/claude.session"   # **for which ③ conversation** a session was last started, and **which session** (two lines)
WORKDIR_POINTER = "local/workdir"   # points to the deploy directory: claude works here
INSTANCE_DIR = ".aaio"          # name of the instance directory in the deploy layout
CONFIG_NAME = "config.toml"         # the config file in the global directory (the blocks live here)
CONFIG_POINTER = "local/config"     # the instance's pointer to its block: one line with the block name (written by recruit)
ERR_NAME = "local/claude.err"       # a copy of claude's stderr goes here for debugging
DEFAULT_PERMISSION_MODE = "bypassPermissions"   # unattended in the background: must be a mode that skips questions
DEFAULT_PROMPT = "Check .aaio/inbox for new messages."

FAIL_NO_HOME = "cannot read {p} (the instance must be created by recruit)"

# The two ways claude says "this session's books are off" (the fallback recognizes these):
#   already in use        — the --session-id is already taken (started last time, not recorded)
#   No conversation found — the --resume session is gone (cleared / never created)
SESSION_LOST = ("already in use", "No conversation found")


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
    """claude's working directory: the deploy directory (`local/workdir` pointer, written by recruit)."""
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
    the block's shape itself (this one knows model / permission_mode / config_dir; pi, codex and agy know their own).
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

def claude_session_id(sid: str) -> str:
    """③'s conversation id (32 hex digits) → standard UUID shape, for claude's --session-id/--resume."""
    h = "".join(c for c in sid.lower() if c in "0123456789abcdef")[:32].ljust(32, "0")
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def current_session(inst: Path) -> str:
    try:
        return (inst / SESSION_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_mark(inst: Path) -> tuple[str, str]:
    """→ (for **which ③ conversation** it was last started, **which claude session**). Two empty strings if neither.

    `local/claude.session` has two lines: line 1 = ③'s conversation id, line 2 = claude's session id.
    Old instances only have line 1 — claude's session id was then derived **deterministically** from ③'s id
    (`claude_session_id`); it is derived the same way, so behavior is unchanged.
    """
    try:
        lines = (inst / SESSION_MARK).read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", ""
    sid = lines[0].strip() if lines else ""
    if len(lines) > 1 and lines[1].strip():
        return sid, lines[1].strip()
    return sid, (claude_session_id(sid) if sid else "")


def mark_session(inst: Path, sid: str, cid: str) -> None:
    """Record "which claude session this ③ conversation uses" — **before starting claude**.

    It used to be recorded only after a successful run, so a tick that "started and broke off" (stop / timeout / killed)
    left no trace: next time it was treated as a new conversation and claimed the same id with `--session-id`, claude
    answered `already in use` and exited — not a line on stdout, ③ could only record an error, and it **never recovered**.
    Recording first avoids that: the tick that broke off also goes `--resume` next time.
    """
    path = inst / SESSION_MARK
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(f"{sid}\n{cid}\n", encoding="utf-8")
    os.replace(tmp, path)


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


# ── The claude command ───────────────────────────────────────────────

def claude_cmd() -> list:
    override = os.environ.get("AAIO_TEST_CLAUDE_CMD")
    return shlex.split(override) if override else [CLAUDE]


def turn_cmd(sid: str, fresh: bool, prompt: str, block: dict) -> list:
    """One headless call: stream-json output; the whole round trip is finished when it returns."""
    session = ["--session-id", sid, "-n", inst_name(sid)] if fresh else ["--resume", sid]
    model = ["--model", block["model"]] if block.get("model") else []
    mode = str(block.get("permission_mode") or DEFAULT_PERMISSION_MODE)
    return [*claude_cmd(), "-p", *session, *model, "--permission-mode", mode,
            "--output-format", "stream-json", "--verbose", prompt]  # fmt: skip


def inst_name(sid: str) -> str:
    """Name for the session: dashes removed, just needs to be presentable (claude only uses it to label the conversation)."""
    return "aaio-" + sid.replace("-", "")[:8]


def adapter_env(block: dict) -> dict:
    env = dict(os.environ)
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"    # memory lives only in the instance's own documents (as in the reference project)
    if block.get("config_dir"):
        env["CLAUDE_CONFIG_DIR"] = str(Path(str(block["config_dir"])).expanduser())
    return env


# ── Translating claude's stream-json into our events ─────────────────

def block_text(content) -> str:
    """A tool_result's content may be a string or an array of [{type:text,text}]."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(c.get("text", "") for c in content
                       if isinstance(c, dict) and c.get("type") == "text")
    return ""


SUBAGENT_STATUS = {"completed": "completed", "failed": "failed", "killed": "stopped", "stopped": "stopped"}
BEAT_NAME = "local/subagent.beat"   # touched on every subagent activity: the roster / observer's "last activity" uses it


def span_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def touch_beat(inst: Path) -> None:
    path = inst / BEAT_NAME
    path.touch()


def subagent_transcript(block: dict, cwd: Path, session: str, task: str) -> str:
    """claude's separate record of a subagent: `<config dir>/projects/<cwd with dashes>/<session>/subagents/agent-<task>.jsonl`.
    Empty string if not found (the path rule is claude's private business; a wrong guess just is not reported, nothing else is affected)."""
    if not session or not re.fullmatch(r"[\w-]+", task):
        return ""
    base = Path(str(block.get("config_dir") or "~/.claude")).expanduser()
    path = base / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / session / "subagents" / f"agent-{task}.jsonl"
    return str(path) if path.is_file() else ""


class Translator:
    """One stream-json line from claude → zero or more of our events, emitted straight to ③.

    `tool_use` blocks carry claude's id; `tool_result` events look up the tool's name by id (the contract requires `name`,
    and claude's result blocks do not record it).

    **The last reply of each segment is held back** (`pending`) until the `result` line right after it: its usage goes on
    that reply. **It is stored as soon as `result` arrives**, without waiting for the process to exit — `claude
    -p` does not necessarily exit after giving a result: if the model started work in its own background mode, it waits for
    that to finish, lets the model say more, and gives another `result` line, so one call can contain **several segments and
    several `result` lines**. Holding until exit used to hide the reply from the log while background work ran, and a timeout kill lost it.

    **While a subagent is running nothing is held**: its `result` can come minutes later, so each main reply is
    stored at once with only its own `prompt_tokens`, like any reply that is not the segment's last. The segment's
    completion / total from that late `result` then have no reply to sit on; they are carried onto the next reply
    stored in this call (added to its own), so the observer's running total stays right. If no reply follows before
    the process exits, that carried part is not reported (usage is optional).

    **The three usage numbers each have their own meaning** (measured on `claude -p` stream-json):
      · `prompt_tokens`     = the input of **this reply's request** (new input + cache write + cache read in its own
                              `message.usage`) — the observer uses it as the anchor for context size and wants "how much
                              went into the last request". The input in `result.usage` is **the sum over all requests of the
                              segment** (30 tool calls in a segment = 30 contexts) and cannot be the anchor;
      · `completion_tokens` = the output in `result.usage` (segment total; each reply's own output number is a snapshot
                              from the start of the stream and not accurate);
      · `total_tokens`      = the summed input in `result.usage` + output — what the segment **really consumed**; the
                              observer adds these up into "how much this conversation used in total". **So it is not the sum of the first two.**
    """

    def __init__(self, model: str, beat=None, transcript=None):
        self.model = model
        self.beat = beat                   # called on subagent activity (refreshes the heartbeat file); None = ignore
        self.transcript = transcript       # (claude session id, task_id) → path of the subagent record; None = not reported
        self.agents: dict[str, dict] = {}  # running subagents: task_id → {description, started}
        self.deferred: list[dict] = []     # subagent start/end notes queued behind the held reply
        self.names: dict[str, str] = {}
        self.result: dict | None = None
        self.pending: dict | None = None   # the segment's last reply: held until the usage in `result` can be attached
        self.pending_input = 0             # input tokens of the held reply's **own request** (context anchor)
        self.carried: dict = {}            # completion / total of a `result` whose reply was already stored
        self.rate_limit: dict | None = None    # content of the latest `rate_limit_event` in the stream (for usage limits)
        self.emitted = 0                   # events emitted so far (did this turn produce anything; checked by the fallback retry)

    def _emit(self, type_: str, payload: dict) -> None:
        """Emit an event and count it (`emitted`)."""
        self.emitted += 1
        emit_event(type_, payload)

    def _flush_pending(self) -> None:
        """**Store the held reply now** (without `result`'s usage, only its own `prompt_tokens`).

        usage belongs only to the last reply of the turn, so normally it is held until `flush()`. But **event order** is
        hard: claude's stream goes `assistant` (says something / calls a tool) → `user` (tool result) → `assistant` …, and we
        emit the result as soon as it arrives (`_user`) — if the previous reply were still held, the log would show "result
        before call", the observer could not pair them (the result block cannot find its call), and the model would see the
        order reversed next time. So: **before emitting anything else, store the held reply.**
        """
        if self.pending is None:
            return
        if "usage" not in self.pending and self.pending_input:
            # Not the segment's last reply: only attach its own request's input. While a turn runs the roster / observer
            # then have an accurate context reading; no completion / total, so the observer's running total still only counts `result`.
            self.pending["usage"] = {"prompt_tokens": self.pending_input}
        if self.carried:
            usage = self.pending.setdefault("usage", {})
            for key, value in self.carried.items():
                usage[key] = usage.get(key, 0) + value
            self.carried = {}
        self._emit("assistant_message", self.pending)
        self.pending = None
        for note in self.deferred:
            self._emit("user_note", note)
        self.deferred = []

    def feed(self, ev: dict) -> None:
        kind = ev.get("type")
        if ev.get("parent_tool_use_id"):
            # Subagent text and tools: claude mixes them into the same stream, told apart only by this field. Not logged —
            # otherwise the observer would take the subagent's words for the main line, the context reading would come from the
            # subagent's request, and a subagent reading the inbox would count as the main line reading it. Only the heartbeat is touched so "last activity" moves; details are in claude's own subagent record.
            self._beat()
            return
        if kind == "system":
            self._system(ev)
            return
        if kind == "assistant":
            # On hitting a limit claude synthesizes a reply itself ("You've hit your session limit · resets …"), and that record
            # carries the same limit information (measured in local transcripts: `apiErrorParams.rate_limit_info`, status = rejected)
            params = ev.get("apiErrorParams")
            info = params.get("rate_limit_info") if isinstance(params, dict) else None
            if isinstance(info, dict):
                self.rate_limit = info
            self._assistant(ev.get("message") or {})
        elif kind == "user":
            self._user(ev.get("message") or {})
        elif kind == "rate_limit_event":
            info = ev.get("rate_limit_info")
            self.rate_limit = info if isinstance(info, dict) else None
        elif kind == "result":
            self.result = ev
            self._settle(ev)                # this segment ends here: attach usage and store at once (no waiting for exit)

    def _beat(self) -> None:
        if self.beat is not None:
            try:
                self.beat()
            except OSError:
                pass

    def _note(self, text: str, task: str) -> None:
        """Subagent start / end: one `user_note` each (not for the model, only for people)."""
        note = {"kind": "subagent", "text": text, "task": task}
        if self.pending is None:
            self._emit("user_note", note)
        else:
            # A reply is still held: queue behind it. Do not force it out for this — it may be waiting for its `result` line
            # to attach usage (when a background subagent finishes, the main segment's `result` often has not come yet).
            self.deferred.append(note)

    def _system(self, ev: dict) -> None:
        """In claude's `system` lines only subagent start/end are recognized (`task_type: local_agent`; background bash sends the same lines, ignored)."""
        sub = ev.get("subtype")
        task = str(ev.get("task_id") or "")
        if sub == "task_started" and ev.get("task_type") == "local_agent" and task:
            desc = str(ev.get("description") or "").strip() or "(no description)"
            # From here until it ends nothing is held: store a held reply now, its `result` may be minutes away.
            self._flush_pending()
            self.agents[task] = {"description": desc, "started": time.time()}
            kind = str(ev.get("subagent_type") or "").strip()
            self._note(f"Subagent started: {desc}" + (f" ({kind})" if kind else ""), task)
        elif sub == "task_progress" and task in self.agents:
            self._beat()
        elif sub == "task_notification" and task in self.agents:
            agent = self.agents.pop(task)
            usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
            status = str(ev.get("status") or "")
            facts = [SUBAGENT_STATUS.get(status, status or "unknown status")]
            ms = usage.get("duration_ms")
            seconds = ms / 1000 if isinstance(ms, (int, float)) else time.time() - agent["started"]
            facts.append(span_text(seconds))
            tools = usage.get("tool_uses")
            if isinstance(tools, int) and tools > 0:
                facts.append(f"tools ×{tools}")
            text = f"Subagent finished: {agent['description']} ({', '.join(facts)})"
            where = self._where(ev, task)
            if where:
                text += f"\nTranscript: {where}"
            self._note(text, task)

    def _where(self, ev: dict, task: str) -> str:
        if self.transcript is None:
            return ""
        try:
            return str(self.transcript(str(ev.get("session_id") or ""), task) or "")
        except OSError:
            return ""

    def _assistant(self, message: dict) -> None:
        blocks = []
        for c in message.get("content") or []:
            if not isinstance(c, dict):
                continue
            t = c.get("type")
            if t == "text" and (c.get("text") or "").strip():
                blocks.append({"kind": "text", "text": c["text"]})
            elif t == "thinking" and (c.get("thinking") or "").strip():
                blocks.append({"kind": "thinking", "provider": "claude", "model": self.model,
                               "opaque_b64": base64.b64encode(c["thinking"].encode("utf-8")).decode("ascii")})
            elif t == "tool_use":
                self.names[c.get("id", "")] = c.get("name", "")
                blocks.append({"kind": "tool_use", "id": c.get("id", ""),
                               "name": c.get("name", ""), "input": c.get("input") or {}})
        if blocks:
            self._flush_pending()            # more replies follow: usage does not belong to the previous one, store it first
            self.pending = {"blocks": blocks}
            self.pending_input = self._input_of(message.get("usage"))
            if self.agents:
                # A subagent is running: the segment's `result` may come minutes later — store now.
                self._flush_pending()

    @staticmethod
    def _num(raw, key: str) -> int:
        value = raw.get(key) if isinstance(raw, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

    def _input_of(self, raw) -> int:
        """The input in one claude usage: new input + cache write + cache read (all three are context really sent)."""
        return (self._num(raw, "input_tokens") + self._num(raw, "cache_creation_input_tokens")
                + self._num(raw, "cache_read_input_tokens"))

    def usage(self, result: dict | None) -> dict:
        """The usage the held reply should carry → the contract's shape (meaning of the three numbers in the class docstring).

        `result` = the `result` line right after it; without one (the process vanished midway) only the anchor can be reported.
        Returns empty if nothing can be reported: the observer then has no exact anchor and estimates by characters, which is
        allowed (`usage` is optional in the contract). If the reply itself has no usage (old versions / fakes), the anchor falls back to the summed input of `result`.
        """
        raw = (result or {}).get("usage")
        spent_in, spent_out = self._input_of(raw), self._num(raw, "output_tokens")
        anchor = self.pending_input or spent_in
        out = {}
        if anchor:
            out["prompt_tokens"] = anchor
        if spent_in or spent_out:
            out["completion_tokens"] = spent_out
            out["total_tokens"] = spent_in + spent_out
        return out

    def _settle(self, result: dict | None) -> None:
        """Attach usage to the held reply and store it. Nothing held but a `result` came: its reply was already
        stored while a subagent ran, so carry completion / total onto the next reply."""
        if self.pending is None:
            raw = (result or {}).get("usage")
            spent_in, spent_out = self._input_of(raw), self._num(raw, "output_tokens")
            if spent_in or spent_out:
                self.carried["completion_tokens"] = self.carried.get("completion_tokens", 0) + spent_out
                self.carried["total_tokens"] = self.carried.get("total_tokens", 0) + spent_in + spent_out
            return
        usage = self.usage(result)
        if usage:
            self.pending["usage"] = usage
        self._flush_pending()

    def flush(self) -> None:
        """Fallback: the process has exited and a reply is still held (its `result` never came — crashed / killed midway).

        Normally it was stored when `result` arrived (`feed`), and nothing is left to do. A reply without its `result` only
        gets the anchor (its own request's input); **the previous segment's `result` is never borrowed**.
        """
        self._settle(None)
        for task, agent in list(self.agents.items()):      # the process exited and it never reported an end: most likely taken down together
            self.agents.pop(task)
            self._note(f"Subagent cut off without reporting an end: {agent['description']}"
                       f" (ran {span_text(time.time() - agent['started'])})", task)

    def _user(self, message: dict) -> None:
        for c in message.get("content") or []:
            if not isinstance(c, dict) or c.get("type") != "tool_result":
                continue
            self._flush_pending()        # the result follows some call: let that call be stored first (order)
            tid = c.get("tool_use_id", "")
            self._emit("tool_result", {"tool_use_id": tid,
                                       "inline": block_text(c.get("content")),
                                       "is_error": bool(c.get("is_error")),
                                       "name": self.names.get(tid, "tool")})

    def outcome(self) -> tuple:
        """→ (ok, error). No result line = the process exited abnormally."""
        if self.result is None:
            return False, {"class": "transient", "message": "claude gave no result (the process exited abnormally)"}
        if self.result.get("is_error") or self.result.get("subtype") != "success":
            detail = (self.result.get("result") or self.result.get("error")
                      or self.result.get("subtype") or "unknown")
            return False, {"class": "transient", "message": str(detail)[:500]}
        return True, None


# ── One call ─────────────────────────────────────────────────────────

def turn(inst: Path, block: dict, cid: str, fresh: bool, prompt: str) -> tuple[int, Translator, str]:
    """Start claude once and translate its stream-json into events.

    → (exit code, translator, **this call's** stderr). stderr is cut to this call's part only (offset recorded before
    starting): `session_lost()` relies on it to recognize "this session's books are off".
    """
    cmd = turn_cmd(cid, fresh, prompt, block)
    (inst / "local").mkdir(exist_ok=True)
    err_path = inst / ERR_NAME
    cwd = workdir(inst)
    translator = Translator(str(block.get("model") or ""), beat=lambda: touch_beat(inst),
                            transcript=lambda session, task: subagent_transcript(block, cwd, session, task))
    with open(err_path, "ab") as err:
        start = err.tell()
        proc = subprocess.Popen(cmd, cwd=str(cwd), env=adapter_env(block),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue            # non-JSON lines (claude noise) are ignored
                if isinstance(ev, dict):
                    translator.feed(ev)
            proc.wait()
        finally:
            if proc.poll() is None:     # we were interrupted (③ kills the process group): take claude down with us
                proc.kill()
                proc.wait()
    save_quota(inst, translator.rate_limit)
    with open(err_path, "rb") as err:
        err.seek(start)
        note = err.read().decode("utf-8", "replace")
    return proc.returncode, translator, note


QUOTA_NAME = "local/quota.json"     # the latest quota snapshot seen: read out when tokens are clicked in the observer (INTERFACE §5.13)


def save_quota(inst: Path, info: dict | None) -> None:
    """Store the latest `rate_limit_event` in the stream as `local/quota.json` (generic shape, see INTERFACE §5.13).

    If none came this time, the old one is left (it carries its own `ts`, and the observer shows how old it is). If it cannot
    be written, never mind — quota is only for people and must not fail the turn.
    """
    if not isinstance(info, dict):
        return
    windows = info.get("unifiedWindows") if isinstance(info.get("unifiedWindows"), dict) else {}
    rows = [{"name": str(name),
             "utilization": _stamp(w.get("utilization")) if isinstance(w.get("utilization"), (int, float)) else None,
             "resets_at": int(_stamp(w.get("resetsAt"))) or None}
            for name, w in windows.items() if isinstance(w, dict)]
    record = {"ts": int(time.time()), "source": "claude", "status": str(info.get("status") or "") or None,
              "type": str(info.get("rateLimitType") or "") or None,
              "resets_at": int(_stamp(info.get("resetsAt"))) or None, "windows": rows}
    tmp = inst / (QUOTA_NAME + ".tmp")
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        tmp.replace(inst / QUOTA_NAME)
    except OSError:
        pass


def session_lost(error: dict | None, note: str) -> bool:
    """Is claude saying "this session's books are off" (`--session-id` collision / `--resume` session missing).

    The test is those two sentences in its stderr (`SESSION_LOST`) — the wording in the `result` line is checked too;
    with the same wording, either one is enough.
    """
    blob = f"{note}\n{(error or {}).get('message', '')}"
    return any(mark in blob for mark in SESSION_LOST)


# ── Usage limits: recognize them, read the reset time, leave ③ a note ──
#
# After hitting a usage limit, retrying only hits it again — wait until it resets. This is specific to claude, so it is
# recognized here; but **only ③ decides whether to start the adapter**, so this does just two things: report an error as
# usual (③ logs it, writes ERROR.md, backs off), and leave a "do not call me before T" note in `local/hold` — ③ checks it before calling us.
#
# The reset time comes first from the `rate_limit_event` in claude's stream (structured; measured to appear on every call):
#     {"status": "allowed_warning", "rateLimitType": "seven_day", "resetsAt": 1792252800,
#      "unifiedWindows": {"five_hour": {"utilization": 0.81, "resetsAt": 1791783600}, "seven_day": {…}}}
# What a real hit looks like is taken from **local claude transcripts** (19 real limit errors in `~/.claude*/projects/**.jsonl`,
# version 2.1.292): claude synthesizes a reply "You've hit your session limit · resets 6pm (America/New_York)", and the
# record carries `error: "rate_limit"`, `apiErrorStatus: 429`,
#     "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": 1791388200, "rateLimitType": "five_hour", …}}
# so "`status` not starting with allowed = rejected", and the reset time is `resetsAt`. **The stream-json form at that
# moment has never been captured** — transcripts and stream are two outputs; so when it is not recognized, the error text
# is checked as well (the old system's way: contains `limit`, time read from "resets 6pm (…)"). If neither gives a time, no note is left and it backs off like an ordinary error — it may just try a few times early.

HOLD = "local/hold"                 # the note for ③: `{"until": timestamp, "reason": "…"}` (read by ③'s read_hold)
LIMIT_MARGIN_SECONDS = 120          # wait this much longer after the reset before trying
LIMIT_TEXT_MAX_HOURS = 6            # a time read from the error text further away than this is not trusted (probably misread)
LIMIT_RE = re.compile(r"\blimit\b", re.I)
LIMIT_RESET_RE = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*\(([^)]+)\)", re.I)
LIMIT_TEXT = "claude usage limit ({label}): resets at {at}; work continues automatically then. This is not a wrong approach."
LIMIT_LABELS = {"five_hour": "5 hours", "seven_day": "7 days"}


def _stamp(value) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def reset_from_text(detail: str, now: float) -> float:
    """Read the reset time from the error text ("… resets 6pm (America/New_York)"); 0 if unreadable or unreasonable."""
    m = LIMIT_RESET_RE.search(detail or "")
    if not m:
        return 0.0
    hour, minute, ampm, zone = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower(), m.group(4).strip()
    if ampm:
        if not 1 <= hour <= 12:
            return 0.0
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59:
        return 0.0
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(zone)
    except Exception:               # unknown time zone name (or no tzdata on the machine)
        return 0.0
    local_now = datetime.datetime.fromtimestamp(now, tz)
    reset = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if reset <= local_now:
        reset += datetime.timedelta(days=1)
    stamp = reset.timestamp()
    return stamp if stamp - now <= LIMIT_TEXT_MAX_HOURS * 3600 else 0.0


def usage_limit(info: dict | None, detail: str, now: float) -> tuple:
    """Did this failure hit a usage limit → `(hit or not, reset timestamp or 0, which window)`."""
    info = info if isinstance(info, dict) else {}
    status = str(info.get("status") or "")
    if status and not status.startswith("allowed"):             # structured: rejected
        return True, _stamp(info.get("resetsAt")), str(info.get("rateLimitType") or "")
    if not LIMIT_RE.search(detail or ""):
        return False, 0.0, ""
    windows = info.get("unifiedWindows") if isinstance(info.get("unifiedWindows"), dict) else {}
    full = {name: _stamp(w.get("resetsAt")) for name, w in windows.items()
            if isinstance(w, dict) and _stamp(w.get("utilization")) >= 1.0 and _stamp(w.get("resetsAt"))}
    if full:                                                    # windows used up: wait for the one that resets last
        name = max(full, key=full.get)
        return True, full[name], name
    return True, reset_from_text(detail, now), ""


def note_limit(inst: Path, translator: "Translator", error: dict | None) -> dict | None:
    """A failure that is a usage limit with a readable reset time: leave a note (`local/hold`) and replace the error text with plain words."""
    now = time.time()
    hit, until, window = usage_limit(translator.rate_limit, (error or {}).get("message", ""), now)
    if not hit or until <= now:
        return error                        # not a limit, or no readable time: treat as an ordinary error
    until += LIMIT_MARGIN_SECONDS
    label = LIMIT_LABELS.get(window, window or "unknown window")
    at = time.strftime("%m-%d %H:%M", time.localtime(until))
    tmp = inst / (HOLD + ".tmp")
    try:
        tmp.write_text(json.dumps({"until": until, "reason": f"claude usage limit ({label})"},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, inst / HOLD)
    except OSError:
        return error
    return {"class": "transient", "message": LIMIT_TEXT.format(label=label, at=at)}


def run(inst: Path) -> dict:
    home = global_home(inst)
    block = config_block(inst, home)
    sid = current_session(inst)                     # ③'s conversation id (may be empty)
    prompt = wake_text()
    mark_sid, mark_cid = read_mark(inst)
    resume = bool(mark_cid) and mark_sid == sid     # a claude session was already started for **this** ③ conversation
    cid = mark_cid if resume else claude_session_id(sid or str(time.time_ns()))

    mark_session(inst, sid, cid)        # record **before starting**: if this tick breaks off, next time still knows whom to --resume
    code, translator, note = turn(inst, block, cid, not resume, prompt)
    ok, error = translator.outcome()
    if not ok and not translator.emitted and session_lost(error, note):
        # claude's books for this session are off (id taken / session gone): try once more with a **brand new** one.
        # Only if this turn emitted no event at all — once something was emitted, do not redo it, or the log would hold two copies.
        cid = str(uuid.uuid4())
        mark_session(inst, sid, cid)
        code, translator, note = turn(inst, block, cid, True, prompt)
        ok, error = translator.outcome()

    translator.flush()              # fallback: the reply that exited without `result` (normal ones were stored when `result` came)
    if ok:
        mark_session(inst, sid, cid)        # record "which claude session this ③ conversation uses"
        return {"ok": True}
    return {"ok": False, "error": note_limit(inst, translator, error)}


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
                                         "message": f"claude adapter internal error: {type(e).__name__}: {e}"}}
    emit({"kind": "result", **result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
