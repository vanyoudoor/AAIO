#!/usr/bin/env python3
"""fake-codex.py — a fake codex: prints the JSONL of `codex exec --json` from a script, never sends a real request.

For regression: `AAIO_TEST_CODEX_CMD="<python> …/fake-codex.py"` swaps `codex` for it. It is called the way real codex is:
`exec [resume <thread>] --json … <prompt>`.

- appends the whole argv to `<instance>/fake/codex.argv` (one JSON per line); regression uses it to see "new conversation / which thread was resumed".
- first prints a `thread.started` line: on resume it uses the thread id from argv; a new conversation gets a new one (`thread-<call number>`).
  If the script's first line is `{"__no_thread": true}`, nothing is printed (simulates "died while starting").
- then prints each line of `<instance>/fake/codex.jsonl` to stdout as is. The script may contain `{"__action": …}`:
  `move_inbox` (move inbox messages into read/), `stderr` (write one stderr line, with `text`), `exit` (with `code`, exit at once),
  `sleep` (with `seconds`). Any line may carry `"nth": n` to take effect only on the **n-th call**.

Instance dir = `.aaio` under cwd (codex's cwd is the deploy dir).
"""
import json
import shutil
import sys
import time
from pathlib import Path

SCRIPT_NAME = "fake/codex.jsonl"
ARGV_NAME = "fake/codex.argv"


def main() -> int:
    inst = Path.cwd() / ".aaio"
    (inst / "fake").mkdir(parents=True, exist_ok=True)
    with open(inst / ARGV_NAME, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
    nth = len((inst / ARGV_NAME).read_text(encoding="utf-8").strip().splitlines())
    args = sys.argv[1:]
    thread = args[args.index("resume") + 1] if "resume" in args else f"thread-{nth}"
    try:
        lines = [l.strip() for l in (inst / SCRIPT_NAME).read_text(encoding="utf-8").splitlines() if l.strip()]
    except OSError:
        lines = []
    evs = []
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            evs.append(line)
            continue
        if isinstance(ev, dict) and ev.get("nth") and int(ev["nth"]) != nth:
            continue
        if isinstance(ev, dict):
            ev.pop("nth", None)
        evs.append(ev)
    if not (evs and isinstance(evs[0], dict) and evs[0].get("__no_thread")):
        print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
    for ev in evs:
        if isinstance(ev, str):
            print(ev, flush=True)
            continue
        action = ev.get("__action")
        if ev.get("__no_thread"):
            continue
        if action == "move_inbox":
            done = inst / "inbox" / "read"
            done.mkdir(parents=True, exist_ok=True)
            for p in sorted((inst / "inbox").glob("*.md")):
                shutil.move(str(p), str(done / p.name))
        elif action == "stderr":
            print(ev.get("text", ""), file=sys.stderr, flush=True)
        elif action == "exit":
            return int(ev.get("code", 0))
        elif action == "sleep":
            time.sleep(float(ev.get("seconds", 0)))
        else:
            print(json.dumps(ev, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
