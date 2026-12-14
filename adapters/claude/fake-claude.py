#!/usr/bin/env python3
"""fake-claude.py — a fake claude: prints stream-json from a script, never sends a real request.

For regression: `AAIO_TEST_CLAUDE_CMD="<python> …/fake-claude.py"` swaps `claude` for it.
It is called the way claude is (`-p … --output-format stream-json --verbose <prompt>`):

- appends the whole argv to `<instance>/fake/claude.argv` (one JSON per line) and writes the prompt to
  `<instance>/fake/claude.prompt`; regression uses these to check "new conversation got --session-id / resume got --resume".
- prints each line of `<instance>/fake/claude.jsonl` to stdout as is; the script is the
  stream-json lines claude would print (system / assistant / user(tool_result) / result).
- the script may contain `{"__action": …}` lines (fake actions; real claude does these with tools):
  `{"__action": "move_inbox"}`        → move the inbox messages into `inbox/read/`
  `{"__action": "pause"}`             → wait for fake/continue (a test checks the live state)
  `{"__action": "stderr", "text": …}` → write one line to stderr (simulates a claude error)
  `{"__action": "exit", "code": …}`   → exit at once with this code
  Any step, and any plain stream-json line, may carry `"nth": n` to happen only on the **n-th call**
  (regression uses it for "the first call crashes"; `nth` is removed from plain lines before printing).

Instance dir = `.aaio` under cwd (claude's cwd is the deploy dir).
"""
import json
import shutil
import sys
import time
from pathlib import Path

SCRIPT_NAME = "fake/claude.jsonl"
ARGV_NAME = "fake/claude.argv"
PROMPT_NAME = "fake/claude.prompt"
INSTANCE_DIR = ".aaio"


def instance() -> Path:
    return Path.cwd() / INSTANCE_DIR


def record(inst: Path) -> None:
    fake = inst / "fake"
    fake.mkdir(parents=True, exist_ok=True)
    with open(inst / ARGV_NAME, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
    prompt = next((a for a in reversed(sys.argv[1:]) if not a.startswith("-")
                   and a not in ("stream-json", "bypassPermissions")), "")
    (inst / PROMPT_NAME).write_text(prompt + "\n", encoding="utf-8")


def call_count(inst: Path) -> int:
    """Which call this is (how many lines `fake/claude.argv` already has, this one included)."""
    try:
        return len((inst / ARGV_NAME).read_text(encoding="utf-8").strip().splitlines())
    except OSError:
        return 1


def move_inbox(inst: Path) -> None:
    inbox, done = inst / "inbox", inst / "inbox" / "read"
    done.mkdir(parents=True, exist_ok=True)
    for p in sorted(inbox.glob("*.md")):
        shutil.move(str(p), str(done / p.name))


def main() -> int:
    inst = instance()
    record(inst)
    nth = call_count(inst)
    script = inst / SCRIPT_NAME
    try:
        lines = script.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0                       # no script: say nothing, an empty run
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            print(line, flush=True)    # non-JSON lines are printed as is (claude prints noise too)
            continue
        if isinstance(ev, dict) and "__action" in ev:
            if ev.get("nth") and int(ev["nth"]) != nth:
                continue               # this step happens only on the n-th call
            action = ev["__action"]
            if action == "move_inbox":
                move_inbox(inst)
            elif action == "stderr":
                print(ev.get("text") or "", file=sys.stderr, flush=True)
            elif action == "pause":
                deadline = time.monotonic() + 30
                while not (inst / "fake/continue").exists():
                    if time.monotonic() >= deadline:
                        return 1
                    time.sleep(0.05)
            elif action == "exit":
                return int(ev.get("code") or 0)
            continue
        if isinstance(ev, dict) and "nth" in ev:
            if int(ev.pop("nth")) != nth:
                continue               # plain lines can also be printed only on the n-th call ("first call hits the limit, second is fine")
        print(json.dumps(ev, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
