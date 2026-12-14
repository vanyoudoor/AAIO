#!/usr/bin/env python3
"""test_contract.py: locks the blocks' agreement on the event contract.

The same events are **consumed by two blocks**:

  · **instance**: written into a real db and read back (`Log` in `runtime/run.py`): the keys used must not go beyond
    those the contract lists, and required ones must not be missing;
  · **observer**: rendered into blocks for people (`render_event` in `observer/observer_data.py`): must not crash.

The adapters only **produce** events (③ checks each one against the contract before writing; each adapter's translator has
its own unit tests). Neither implementation imports the other (scripts talk only via files and stdio); agreement is held by this
test and `events.json`.

    ./dev/adapters/contract/test_contract.py
"""
import base64
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(HERE)
CONTRACT = json.loads((REPO / "adapters" / "contract" / "events.json").read_text(encoding="utf-8"))
# Once deployed, the lock dispatcher (get_lock.py) sits flat in the global dir;
# here the repo files are loaded directly, so that flat layout has to be added by hand.
sys.path.insert(0, str(REPO / "instance"))
sys.path.insert(0, str(REPO / "instance" / "runtime"))


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sample_events() -> list:
    """One event of each of the five types, fields per the contract (including three kinds of blocks)."""
    return [
        {"type": "user_message",
         "payload": {"text": "inbox has 1 file: 0001.md.", "files": ["0001.md"], "attempt": 0}},
        {"type": "assistant_message",
         "payload": {"blocks": [
             {"kind": "thinking", "provider": "fake", "model": "fake-model",
              "opaque_b64": base64.b64encode("Look first".encode("utf-8")).decode("ascii")},
             {"kind": "text", "text": "Looked; doing it now."},
             {"kind": "tool_use", "id": "call_1", "name": "bash",
              "input": {"description": "see what is in the dir", "command": "ls", "timeout": 5}},
         ], "stop": "tool_calls", "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                                            "total_tokens": 12}}},
        {"type": "tool_result",
         "payload": {"tool_use_id": "call_1", "inline": "0001.md", "is_error": False,
                     "name": "bash", "exit": 0}},
        {"type": "error",
         "payload": {"class": "transient", "message": "HTTP 500", "status": 500}},
        {"type": "user_note",
         "payload": {"kind": "retired", "next": "abc123", "text": "This conversation is retired."}},
    ]


def check_keys(where: str, payload: dict, spec: dict) -> None:
    required, optional = set(spec.get("required", {})), set(spec.get("optional", {}))
    unknown, missing = set(payload) - required - optional, required - set(payload)
    assert not unknown, f"{where}: fields not in the contract: {sorted(unknown)}"
    assert not missing, f"{where}: required fields missing: {sorted(missing)}"


def check_instance(events: list) -> None:
    """Instance side: really write into the db, really read back, check each against the contract."""
    step = load(REPO / "instance" / "runtime" / "run.py", "driver_under_test")
    work = Path(tempfile.mkdtemp(prefix="contract-"))
    try:
        (work / "local").mkdir(parents=True)
        log = step.Log(work)
        for event in events:
            log.append(event["type"], event["payload"])
        read_back = step.Log(work).events
        assert len(read_back) == len(events), "as many events read back as written"
        for original, got in zip(events, read_back):
            assert got["type"] == original["type"], "type mismatch"
            spec = CONTRACT["events"][got["type"]]
            check_keys(f"instance/{got['type']}", got["payload"], spec)
            if got["type"] == "assistant_message":
                for block in got["payload"]["blocks"]:
                    block_spec = CONTRACT["blocks"].get(block.get("kind"))
                    assert block_spec, f"instance: no such block in the contract: {block.get('kind')}"
                    check_keys(f"instance/block {block['kind']}", block, block_spec)
                usage = got["payload"].get("usage")
                if usage is not None:        # optional reading: if reported, only the keys the contract lists
                    assert isinstance(usage, dict), "instance/usage: should be an object"
                    check_keys("instance/usage", usage, CONTRACT["usage"])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_observer(events: list) -> None:
    """Observer side: every event type renders (block shape; single-argument call = no looking up inbox bodies on disk)."""
    observer = load(REPO / "observer" / "observer_data.py", "observer_under_test")
    for i, event in enumerate(events):
        blocks = observer.render_event(dict(event, seq=i + 1, ts=0))
        assert isinstance(blocks, list) and blocks, f"{event['type']} rendered nothing"
        for block in blocks:
            assert isinstance(block["text"], str), "a block should have expanded text"
            assert isinstance(block["folded"], str), "a block should have folded text"
            assert isinstance(block["fold"], bool), "a block should say whether it folds by default"
            assert block["lines"] >= 1 or not block["text"], "a block should report its line count"


def main() -> int:
    events = sample_events()
    for type_ in {e["type"] for e in events}:
        assert type_ in CONTRACT["events"], f"the contract's events.json has no {type_}"
    check_instance(events)
    print("instance side: written and read back, keys of all five event types in the contract ✓")
    check_observer(events)
    print("observer side: the same events all rendered into blocks ✓")
    print("\ncontract agreement: passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
