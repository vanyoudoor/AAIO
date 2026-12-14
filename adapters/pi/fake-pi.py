#!/usr/bin/env python3
"""fake-pi.py — a fake pi: prints the JSONL of `pi -p --mode json` from a script, never sending a real request.

For regression tests: `AAIO_TEST_PI_CMD="<python> …/fake-pi.py"` replaces the real pi command with it.

- The whole argv is appended to `<instance>/fake/pi.argv` (one JSON per line) — regression tests check the session id and wake text there.
- First prints a `session` line (id taken from the argv after `--session-id`) and `agent_start`.
- Then prints each line of `<instance>/fake/pi.jsonl` to stdout as is. The script may contain `{"__action": …}` lines:
  `move_inbox` (move inbox messages into read/), `stderr` (write a stderr line, with `text`), `exit` (with `code`, exit at once), `sleep` (with `seconds`), `write_abort` / `drop_abort` (write / delete a cleanup note like a wrapper script).
  Any line may carry `"nth": n` to apply only on **the nth call**.
- Without `__no_settle` in the script, `agent_end` + `agent_settled` are added at the end (how a real pi finishes normally).

Instance directory = `.aaio` under the cwd (pi's cwd is the deploy directory).

**Replies mode** (when `<instance>/fake/replies.json` exists): acts like a scripted model inside pi's loop, so
runtime-side regression scenarios can run on the default adapter. The script is

    {"replies": [{"text": "…", "thinking": "…",
                  "tool_calls": [{"name": "bash", "input": {"command": "ls", "timeout": 10}}]},
                 {"error": {"class": "transient", "message": "simulated upstream 500"}},
                 {"die": true}, {"text": "slow", "hang": 30}],
     "default": {"text": "(script used up)"}}

Each model step takes the next entry (the count is kept in `<instance>/fake/seq`, across calls, so an interrupted
call still uses up its entry). An entry with `tool_calls` really runs each `bash` command in the deploy directory and
reports the output, then the next entry follows in the same call; an entry without tool calls ends the call.
`hang` sleeps first, `stream_delay` sleeps (delay × text length / 12) before the reply, `die` exits without a reply,
`error` ends the call with a failed reply (`class: permanent` adds a mark the pi adapter treats as permanent), `usage`
is passed as pi's usage (`input` / `output` / …).
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_NAME = "fake/pi.jsonl"
ARGV_NAME = "fake/pi.argv"
REPLIES_NAME = "fake/replies.json"
SEQ_NAME = "fake/seq"
DEFAULT_REPLY = {"text": "(fake pi: no more replies in the script)"}
DEFAULT_TIMEOUT = 120               # seconds for a bash call without `timeout`
PERMANENT_MARK = "invalid_request_error: "
CHUNK_CHARS = 12


def out(ev: dict) -> None:
    print(json.dumps(ev, ensure_ascii=False), flush=True)


def bump(inst: Path) -> int:
    """Which model step this is (from 1), counted on disk across calls."""
    path = inst / SEQ_NAME
    try:
        n = int(path.read_text(encoding="utf-8").strip() or 0) + 1
    except (OSError, ValueError):
        n = 1
    path.write_text(f"{n}\n", encoding="utf-8")
    return n


def run_bash(inp: dict) -> tuple:
    """→ (text, exit code). Runs in the cwd (the deploy directory), stdout and stderr together."""
    command = str(inp.get("command") or "")
    timeout = float(inp.get("timeout") or DEFAULT_TIMEOUT)
    try:
        done = subprocess.run(["bash", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        text = (e.output or b"").decode("utf-8", "replace")
        return text + f"\n[timed out after {timeout:g} s]", 124
    return done.stdout.decode("utf-8", "replace"), done.returncode


def replay(inst: Path) -> int:
    script = json.loads((inst / REPLIES_NAME).read_text(encoding="utf-8"))
    replies = script.get("replies") or []
    default = script.get("default") or DEFAULT_REPLY
    while True:
        n = bump(inst)
        reply = replies[n - 1] if n <= len(replies) else default
        if reply.get("hang"):
            time.sleep(float(reply["hang"]))
        if reply.get("die"):
            print("fake pi: dying as scripted, no reply", file=sys.stderr, flush=True)
            return 1
        if reply.get("error"):
            err = reply["error"]
            message = str(err.get("message") or "simulated error")
            if err.get("class") == "permanent":
                message = PERMANENT_MARK + message
            out({"type": "message_end", "message": {"role": "assistant", "content": [], "model": "fake-model",
                                                    "stopReason": "error", "errorMessage": message}})
            break
        text = str(reply.get("text") or "")
        if reply.get("stream_delay"):
            time.sleep(float(reply["stream_delay"]) * max(1, len(text) // CHUNK_CHARS))
        content = []
        if reply.get("thinking"):
            content.append({"type": "thinking", "thinking": str(reply["thinking"])})
        if text:
            content.append({"type": "text", "text": text})
        calls = []
        for i, call in enumerate(reply.get("tool_calls") or []):
            cid = f"fake-call-{n}-{i}"
            calls.append((cid, call))
            content.append({"type": "toolCall", "id": cid, "name": call.get("name", "bash"),
                            "arguments": call.get("input") or {}})
        message = {"role": "assistant", "content": content, "model": "fake-model",
                   "stopReason": "toolUse" if calls else "stop"}
        if reply.get("usage"):
            message["usage"] = reply["usage"]
        out({"type": "message_end", "message": message})
        for cid, call in calls:
            name = call.get("name", "bash")
            if name == "bash":
                text, code = run_bash(call.get("input") or {})
            else:
                text, code = f"unknown tool: {name}", 1
            out({"type": "tool_execution_end", "toolCallId": cid, "toolName": name, "isError": code != 0,
                 "result": {"content": [{"type": "text", "text": text}],
                            "structuredContent": {"exit_code": code}}})
        if not calls:
            break
    out({"type": "agent_end", "messages": []})
    out({"type": "agent_settled", "aborted": False})
    return 0


def main() -> int:
    inst = Path.cwd() / ".aaio"
    (inst / "fake").mkdir(parents=True, exist_ok=True)
    with open(inst / ARGV_NAME, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
    nth = len((inst / ARGV_NAME).read_text(encoding="utf-8").strip().splitlines())
    args = sys.argv[1:]
    sid = args[args.index("--session-id") + 1] if "--session-id" in args else "ephemeral"
    try:
        lines = [l.strip() for l in (inst / SCRIPT_NAME).read_text(encoding="utf-8").splitlines() if l.strip()]
    except OSError:
        lines = []
    print(json.dumps({"type": "session", "version": 3, "id": sid}), flush=True)
    print(json.dumps({"type": "agent_start"}), flush=True)
    if (inst / REPLIES_NAME).is_file():
        return replay(inst)
    settle = True
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            print(line, flush=True)
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("nth") and int(ev["nth"]) != nth:
            continue
        ev.pop("nth", None)
        action = ev.get("__action")
        if ev.get("__no_settle"):
            settle = False
        elif action == "move_inbox":
            done = inst / "inbox" / "read"
            done.mkdir(parents=True, exist_ok=True)
            for p in sorted((inst / "inbox").glob("*.md")):
                shutil.move(str(p), str(done / p.name))
        elif action == "stderr":
            print(ev.get("text", ""), file=sys.stderr, flush=True)
        elif action == "exit":
            return int(ev.get("code", 0))
        elif action == "write_abort":       # like a wrapper script: write a cleanup note before starting
            code = ("import pathlib, sys; pathlib.Path(sys.argv[1], 'aborted').write_text(sys.argv[2])")
            note = Path(os.environ["AAIO_INST"]) / "local" / "fakepi.abort"
            note.write_text(json.dumps({"argv": [sys.executable, "-c", code, os.environ["AAIO_INST"],
                                                 os.environ.get("AAIO_SESSION", "")]}), encoding="utf-8")
        elif action == "drop_abort":        # normal end: delete it yourself
            (Path(os.environ["AAIO_INST"]) / "local" / "fakepi.abort").unlink(missing_ok=True)
        elif action == "sleep":
            import time
            time.sleep(float(ev.get("seconds", 0)))
        else:
            print(json.dumps(ev, ensure_ascii=False), flush=True)
    if settle:
        print(json.dumps({"type": "agent_end", "messages": []}), flush=True)
        print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
