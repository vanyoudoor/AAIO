#!/usr/bin/env python3
"""fake-agy.py — a fake agy: prints the NDJSON of `agy -p … --output-format stream-json` from a script, never sends a real request.

For regression: `AAIO_TEST_AGY_CMD="<python> …/fake-agy.py"` swaps `agy` for it.

- appends the whole argv to `<instance>/fake/agy.argv` (one JSON per line); regression uses it to see "new conversation / which conversation was continued".
- first prints an `init` line: with `--conversation <id>` it uses that id; otherwise a new one (`conv-<call number>`).
  If the script's first line is `{"__lost": true}`, the id counts as not found: one warning on stderr, then a new id (as real agy does);
  `{"__no_init": true}` prints no `init` (simulates "died while starting").
- then prints each line of `<instance>/fake/agy.jsonl` to stdout as is. The script may contain `{"__action": …}`:
  `move_inbox` (move inbox messages into read/), `stderr` (write one stderr line, with `text`), `exit` (with `code`, exit at once),
  `sleep` (with `seconds`). Any line may carry `"nth": n` to take effect only on the **n-th call**.

- `-p /usage` (quota query) is not recorded in `agy.argv`, only counted in `fake/agy.usage-calls`: if `fake/agy-usage.json` exists it is printed
  as the data of a `command_result`, otherwise nothing is printed.

Instance dir = `.aaio` under cwd (agy's cwd is the deploy dir).
"""
import json
import shutil
import sys
import time
from pathlib import Path

SCRIPT_NAME = "fake/agy.jsonl"
ARGV_NAME = "fake/agy.argv"


def main() -> int:
    inst = Path.cwd() / ".aaio"
    (inst / "fake").mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:]
    if "-p" in args and args[args.index("-p") + 1:args.index("-p") + 2] == ["/usage"]:
        with open(inst / "fake" / "agy.usage-calls", "a", encoding="utf-8") as f:
            f.write("1\n")
        try:
            data = json.loads((inst / "fake" / "agy-usage.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        print(json.dumps({"event": "command_result", "command": {"name": "usage", "data": data}}), flush=True)
        print(json.dumps({"event": "result", "result": {"conversation_id": "", "status": "SUCCESS"}}), flush=True)
        return 0
    with open(inst / ARGV_NAME, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
    nth = len((inst / ARGV_NAME).read_text(encoding="utf-8").strip().splitlines())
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
    flags = evs[0] if evs and isinstance(evs[0], dict) else {}
    conv = args[args.index("--conversation") + 1] if "--conversation" in args else ""
    if conv and flags.get("__lost"):
        print(f'warning: conversation "{conv}" not found', file=sys.stderr, flush=True)
        conv = ""
    conv = conv or f"conv-{nth}"
    if not flags.get("__no_init"):
        print(json.dumps({"event": "init", "conversation_id": conv, "init": {"cwd": str(Path.cwd())}}), flush=True)
    for ev in evs:
        if isinstance(ev, str):
            print(ev, flush=True)
            continue
        if ev.get("__lost") or ev.get("__no_init"):
            continue
        action = ev.get("__action")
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
            if ev.get("event") == "step_update":
                ev.setdefault("step_update", {})["conversation_id"] = conv
            print(json.dumps(ev, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
