#!/usr/bin/env python3
"""run.py <instance dir> — plugs pi (pi-coding-agent) in as the adapter (④).

Like claude / codex it is a **black-box adapter**: sessions, model and tools are all managed by pi itself; no tool round
trips and no logging here. It only does three things:

1. **Read from disk**: `local/config` (which global config block), `local/session` (③'s current conversation id), the wake
   text at the end of the log.
2. **Start one `pi -p --mode json`**: `--session-dir <instance>/local/pi-sessions --session-id <③'s conversation id>`.
   pi's `--session-id` means "continue if it exists, otherwise create one with this id", so ③'s conversation id **is**
   pi's session id: no separate marker needed (the "record before starting" holds naturally here — wherever it broke
   off, the same id is right next time). When ③ switches conversations (TTL / `fresh`) the id changes and pi starts a new session.
3. **Translate events for ③**: pi's JSONL (`message_end` / `tool_execution_end` / `agent_settled` …) is translated line by
   line into contract events; the last line is the `result`.

The default command is upstream `pi`: model and credentials follow pi's own configuration. For a local model or a
wrapper script (e.g. one that starts a container or a local model server), set `command` in the config block.

When pi fails **its exit code is still 0** (connection failures and upstream errors only show up as `stopReason: "error"`
on the last reply, after it retried a few times itself), so success is judged by the last reply, not the exit code.

    ./run.py <instance dir>

`AAIO_TEST_PI_CMD` replaces the whole command (regression tests use a fake, never a real model).
"""
import base64
import json
import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

# ── Knobs ────────────────────────────────────────────────────────────

PI = "pi"                           # default command (may carry arguments); the block's `command` / `AAIO_TEST_PI_CMD` override it
HOME_POINTER = "local/home"         # the instance's pointer to the global directory (written by recruit)
SESSION_POINTER = "local/session"   # ③'s current conversation id (= pi's session id)
SESSION_DIR = "local/pi-sessions"   # pi's session files live in the instance, not mixed into pi's own sessions/
WORKDIR_POINTER = "local/workdir"   # points to the deploy directory: pi works here
INSTANCE_DIR = ".aaio"          # name of the instance directory in the deploy layout
CONFIG_NAME = "config.toml"         # the config file in the global directory (the blocks live here)
CONFIG_POINTER = "local/config"     # the instance's pointer to its block: one line with the block name (written by recruit)
ERR_NAME = "local/pi.err"           # a copy of pi's stderr goes here for debugging
EXIT_CONFIG = 78                    # the wrapper says "configuration error / retrying will not help" (EX_CONFIG) → permanent
DEFAULT_PROMPT = "Check .aaio/inbox for new messages."

FAIL_NO_HOME = "cannot read {p} (the instance must be created by recruit)"

# Errors that resending cannot fix (configuration / usage); everything else (no connection, 5xx, timeouts) is transient
PERMANENT_MARKS = ("invalid_request_error", "model_not_found", "unauthorized", "invalid api key",
                   "unknown option", "unknown argument")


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
    """pi's working directory: the deploy directory (`local/workdir` pointer, written by recruit)."""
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
    """Which global config block the instance uses: the block name in the `local/config` pointer; the first block if absent / empty."""
    cfg = load_toml(home / CONFIG_NAME)
    blocks = {k: v for k, v in cfg.items() if k.startswith("config") and isinstance(v, dict)}
    try:
        name = (inst / CONFIG_POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        name = ""
    if name:
        return blocks.get(name) or {}
    return next(iter(blocks.values()), {})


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


# ── The pi command ───────────────────────────────────────────────────

def pi_cmd(block: dict) -> list:
    override = os.environ.get("AAIO_TEST_PI_CMD")
    if override:
        return shlex.split(override)
    command = block.get("command")
    return shlex.split(str(command)) if command else shlex.split(PI)


def extra_args(block: dict) -> list:
    value = block.get("extra_args")
    return [str(a) for a in value] if isinstance(value, list) else []


def session_dir(block: dict, inst: Path) -> str:
    """Where session files go: the block's `session_dir` if given (e.g. `/work/.pi-sessions` in a container), otherwise in the instance."""
    return str(block.get("session_dir") or (inst / SESSION_DIR))


def turn_cmd(block: dict, inst: Path, sid: str, prompt: str) -> list:
    """One headless call. Session: `--session-dir` in the instance, `--session-id` is ③'s conversation id (continue if it exists, otherwise create).

    The wake text goes after `--` (so a leading `-` is not taken as an option); pi treats arguments starting with `@` as files, so a space is prepended.
    """
    opts = ["-p", "--mode", "json", "--session-dir", session_dir(block, inst)]
    if sid:
        opts += ["--session-id", sid]
    else:
        opts.append("--no-session")
    if block.get("model"):
        opts += ["--model", str(block["model"])]
    if block.get("thinking"):
        opts += ["--thinking", str(block["thinking"])]
    if prompt.startswith("@"):
        prompt = " " + prompt
    return [*pi_cmd(block), *opts, *extra_args(block), "--", prompt]


# ── Translating pi's JSONL into our events ───────────────────────────

def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def usage_of(raw) -> dict:
    """Each pi reply carries the usage of **that one request**: input is split into new input / cache read / cache write; their sum is the context sent."""
    if not isinstance(raw, dict):
        return {}
    prompt = _int(raw.get("input")) + _int(raw.get("cacheRead")) + _int(raw.get("cacheWrite"))
    out = _int(raw.get("output"))
    total = _int(raw.get("totalTokens")) or prompt + out
    if not (prompt or out):
        return {}
    usage = {"completion_tokens": out, "total_tokens": total}
    if prompt:
        usage["prompt_tokens"] = prompt
    return usage


def result_text(result) -> str:
    """Text of a tool result: the text blocks in `content` joined (image blocks become a placeholder)."""
    if not isinstance(result, dict):
        return str(result or "")
    parts = []
    for c in result.get("content") or []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text":
            parts.append(str(c.get("text") or ""))
        elif c.get("type") == "image":
            parts.append("[image]")
    return "".join(parts)


class Translator:
    """One JSONL line from pi → zero or more of our events, emitted straight to ③.

    Mapping:
      · `message_end` (role = assistant) → one `assistant_message`: `thinking` → thinking block (provider `pi`, original
        text base64), `text` → text block, `toolCall` → tool_use block (with pi's id). usage is attached to **this one** —
        each pi reply carries the numbers of that one request, exactly what the contract wants.
      · `tool_execution_end` → `tool_result` (output text, `isError`; bash's exit code is in `structuredContent.exit_code`).
      · replies with `stopReason` `error` / `aborted`: content is still emitted and the error noted — if the **last** reply
        is still like that, the turn fails (earlier ones are pi's own failures before retrying; a successful retry clears them).
      · everything else (`message_update` streaming fragments, `turn_*`, `agent_*`, `auto_retry_*` …) stays out of the log.
    """

    def __init__(self):
        self.names: dict[str, str] = {}
        self.settled = False            # saw `agent_settled` (pi finished this turn completely)
        self.ended = False              # saw `agent_end`
        self.last_stop = ""             # stopReason of the last reply
        self.last_error = ""            # errorMessage of the last reply
        self.emitted = 0

    def _emit(self, type_: str, payload: dict) -> None:
        self.emitted += 1
        emit_event(type_, payload)

    def feed(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "message_end":
            msg = ev.get("message") or {}
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                self._assistant(msg)
        elif kind == "tool_execution_end":
            self._tool_end(ev)
        elif kind == "agent_end":
            self.ended = True
        elif kind == "agent_settled":
            self.settled = True

    def _assistant(self, msg: dict) -> None:
        model = str(msg.get("model") or "pi")
        blocks = []
        for c in msg.get("content") or []:
            if not isinstance(c, dict):
                continue
            t = c.get("type")
            if t == "thinking" and (c.get("thinking") or "").strip():
                blocks.append({"kind": "thinking", "provider": "pi", "model": model,
                               "opaque_b64": base64.b64encode(c["thinking"].encode("utf-8")).decode("ascii")})
            elif t == "text" and (c.get("text") or "").strip():
                blocks.append({"kind": "text", "text": c["text"]})
            elif t == "toolCall":
                tid = str(c.get("id") or f"pi-call-{len(self.names)}")
                name = str(c.get("name") or "?")
                args = c.get("arguments")
                self.names[tid] = name
                blocks.append({"kind": "tool_use", "id": tid, "name": name,
                               "input": args if isinstance(args, dict) else {"raw": args}})
        self.last_stop = str(msg.get("stopReason") or "")
        self.last_error = str(msg.get("errorMessage") or "") if self.last_stop in ("error", "aborted") else ""
        if not blocks:
            return
        payload = {"blocks": blocks}
        if self.last_stop:
            payload["stop"] = self.last_stop
        usage = usage_of(msg.get("usage"))
        if usage:
            payload["usage"] = usage
        self._emit("assistant_message", payload)

    def _tool_end(self, ev: dict) -> None:
        tid = str(ev.get("toolCallId") or "")
        name = str(ev.get("toolName") or self.names.get(tid) or "?")
        result = ev.get("result") or {}
        out = {"tool_use_id": tid, "name": name, "is_error": bool(ev.get("isError")),
               "inline": result_text(result) or "(no output)"}
        sc = result.get("structuredContent") if isinstance(result, dict) else None
        code = sc.get("exit_code") if isinstance(sc, dict) else None
        if isinstance(code, int) and not isinstance(code, bool):
            out["exit"] = code
        self._emit("tool_result", out)

    def outcome(self, code: int, note: str) -> tuple:
        """→ (ok, error). pi often exits 0 even on failure, so the last reply's stopReason is checked first."""
        if code == EXIT_CONFIG:         # the wrapper says retrying will not help (socket / container missing …)
            detail = tail(note) or "the wrapper reported a configuration error (exit code 78)"
            return False, {"class": "permanent", "message": f"pi cannot start: {detail}"[:500]}
        if self.last_stop in ("error", "aborted"):
            detail = self.last_error or self.last_stop
            return False, {"class": classify(detail), "message": f"pi: {detail}"[:500]}
        if code == 0 and (self.settled or self.ended):
            return True, None
        detail = tail(note) or f"exit code {code}"
        return False, {"class": classify(detail), "message": f"pi gave no result: {detail}"[:500]}


def classify(text: str) -> str:
    low = text.lower()
    return "permanent" if any(m in low for m in PERMANENT_MARKS) else "transient"


def tail(text: str, limit: int = 400) -> str:
    lines = [l for l in (text or "").strip().splitlines() if l.strip()
             and "creating a new session with that id" not in l]
    return "\n".join(lines)[-limit:]


# ── One call ─────────────────────────────────────────────────────────

def run(inst: Path) -> dict:
    home = global_home(inst)
    block = config_block(inst, home)
    sid = current_session(inst)
    prompt = wake_text()
    if not block.get("session_dir"):
        (inst / SESSION_DIR).mkdir(parents=True, exist_ok=True)
    err_path = inst / ERR_NAME
    translator = Translator()
    with open(err_path, "ab") as err:
        start = err.tell()
        proc = subprocess.Popen(turn_cmd(block, inst, sid, prompt), cwd=str(workdir(inst)),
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
            if proc.poll() is None:     # we were interrupted (③ kills the process group): take pi down with us
                proc.kill()
                proc.wait()
    with open(err_path, "rb") as err:
        err.seek(start)
        note = err.read().decode("utf-8", "replace")
    ok, error = translator.outcome(proc.returncode, note)
    return {"ok": True} if ok else {"ok": False, "error": error}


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
    except FileNotFoundError as e:  # the command is missing (pi not installed, or the wrapper is missing): retrying will not help
        result = {"ok": False, "error": {"class": "permanent", "message": f"cannot start pi: {e}"}}
    except Exception as e:          # any surprise must still give a result, so ③ is not left waiting
        result = {"ok": False, "error": {"class": "transient",
                                         "message": f"pi adapter internal error: {type(e).__name__}: {e}"}}
    emit({"kind": "result", **result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
