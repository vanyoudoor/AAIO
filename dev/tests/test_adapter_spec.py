#!/usr/bin/env python3
"""test_adapter_spec.py: what plugging in an adapter must keep to.

  · each adapter's `MANIFEST.toml`: which adapters exist, copy list, dependency declarations (recruit / init both follow it);
  · events ④ emits to ③ are checked against the contract first: non-conforming ones are **not written**, and the tick counts as an error;
  · the cwd when ③ starts ④ = the model's working dir (the deploy dir, the `local/workdir` pointer).

Needs Python 3.11+ (`tomllib`): `python3.11 -m unittest discover -s tests`.
"""
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
sys.path.insert(0, str(REPO / "instance"))
sys.path.insert(0, str(REPO / "instance" / "runtime"))

import recruit  # noqa: E402


def load_step():
    spec = importlib.util.spec_from_file_location("driver_under_test", REPO / "instance" / "runtime" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STEP = load_step()
GOOD_EVENT = {"type": "assistant_message", "payload": {"blocks": [{"kind": "text", "text": "ok"}]}}


class Manifest(unittest.TestCase):
    """Each adapter's MANIFEST.toml: which adapters are known, what is copied."""

    def test_known_adapters(self):
        names = recruit.adapter_names()
        self.assertEqual(set(names) & {"pi", "claude", "codex", "agy"}, {"pi", "claude", "codex", "agy"})
        self.assertNotIn("builtin", names, "removed")

    def test_claude_ships_only_run_py(self):
        plan = recruit.copy_plan("claude")
        self.assertEqual([n for _, dest, names in plan if dest == Path("adapter") for n in names], ["run.py"])
        self.assertEqual({n for _, dest, names in plan if dest == Path("runtime") for n in names},
                         {"run.py", "deliver.py", "inbox_read_evidence.py", "budget_ledger.py"})

    def test_unknown_adapter_stops(self):
        with self.assertRaises(SystemExit):
            recruit.adapter_manifest("no-such-adapter")

    def test_requires_declared(self):
        self.assertEqual(recruit.adapter_manifest("claude").get("requires"), ["claude"])
        self.assertEqual(recruit.adapter_manifest("pi").get("requires"), ["pi"])


class EventContract(unittest.TestCase):
    """③ checks ④'s events against the contract before accepting them."""

    def test_good_events_pass(self):
        for event in (GOOD_EVENT,
                      {"type": "user_message", "payload": {"text": "hi"}},
                      {"type": "tool_result", "payload": {"tool_use_id": "t", "inline": "ok",
                                                          "is_error": False, "name": "bash"}},
                      {"type": "error", "payload": {"class": "transient", "message": "x"}},
                      {"type": "user_note", "payload": {"kind": "retired", "text": "x"}}):
            self.assertEqual(STEP.check_event(event), "", event)

    def test_unknown_type_refused(self):
        self.assertIn("ghost", STEP.check_event({"type": "ghost", "payload": {}}))

    def test_missing_field_refused(self):
        self.assertIn("name", STEP.check_event(
            {"type": "tool_result",
             "payload": {"tool_use_id": "t", "inline": "", "is_error": False}}))

    def test_wrong_type_refused(self):
        self.assertIn("is_error", STEP.check_event(
            {"type": "tool_result",
             "payload": {"tool_use_id": "t", "inline": "", "is_error": "no", "name": "bash"}}))

    def test_bad_block_refused(self):
        self.assertIn("blocks[0]", STEP.check_event(
            {"type": "assistant_message", "payload": {"blocks": [{"kind": "text"}]}}))
        self.assertIn("kind", STEP.check_event(
            {"type": "assistant_message", "payload": {"blocks": [{"kind": "drawing"}]}}))

    def test_not_an_object_refused(self):
        self.assertIn("object", STEP.check_event("I printed debug info to stdout"))

    def test_adapter_own_error_kept(self):
        result = {"ok": False, "error": {"class": "transient", "message": "upstream 500"}}
        self.assertIs(STEP.event_contract_failed(result, ["x"]), result)

    def test_ok_becomes_permanent_error(self):
        out = STEP.event_contract_failed({"ok": True, "cleanup": ["a"]}, ["cannot recognize ghost"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["class"], "permanent")
        self.assertIn("ghost", out["error"]["message"])
        self.assertEqual(out["cleanup"], ["a"])


class Workdir(unittest.TestCase):
    """The cwd when ③ starts ④ = the model's working dir."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.inst = self.tmp / "app" / ".aaio"
        (self.inst / "local").mkdir(parents=True)

    def test_pointer_wins(self):
        (self.inst / "local" / "workdir").write_text(str(self.tmp / "app") + "\n", encoding="utf-8")
        self.assertEqual(STEP.workdir(self.inst), self.tmp / "app")

    def test_falls_back_to_deploy_dir(self):
        self.assertEqual(STEP.workdir(self.inst), self.tmp / "app")

    def test_dead_pointer_falls_back(self):
        (self.inst / "local" / "workdir").write_text(str(self.tmp / "gone") + "\n", encoding="utf-8")
        self.assertEqual(STEP.workdir(self.inst), self.tmp / "app")


FAKE_ADAPTER = """import json, os, sys
inst = sys.argv[1]
json.dump({"cwd": os.getcwd()}, open(inst + "/local/adapter-cwd.json", "w"))
print(json.dumps({"kind": "event", "event": {"type": "ghost", "payload": {}}}), flush=True)
print(json.dumps({"kind": "result", "ok": True}), flush=True)
"""


class ContractEnforced(unittest.TestCase):
    """A real tick: the fake adapter emits non-conforming events → nothing written, this tick records an error."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.inst = self.tmp / "app" / ".aaio"
        for d in ("local", "inbox", "outbox", "sent", "running", "blobs", "adapter"):
            (self.inst / d).mkdir(parents=True)
        (self.inst / "IDENTITY.md").write_text("identity\n", encoding="utf-8")
        (self.inst / "local" / "workdir").write_text(str(self.tmp / "app") + "\n", encoding="utf-8")
        (self.inst / "adapter" / "run.py").write_text(FAKE_ADAPTER, encoding="utf-8")
        (self.inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
        self.run_step()

    def run_step(self):
        proc = subprocess.run([sys.executable, str(REPO / "instance" / "runtime" / "run.py"), str(self.inst)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def events(self):
        log = STEP.Log(self.inst)
        try:
            return list(log.events)
        finally:
            log.conn.close()

    def test_bad_event_not_written_and_step_fails(self):
        events = self.events()
        kinds = [e["type"] for e in events]
        self.assertNotIn("ghost", kinds, kinds)                 # non-conforming: not written
        errors = [e for e in events if e["type"] == "error"]
        self.assertTrue(errors, kinds)
        self.assertEqual(errors[-1]["payload"]["class"], "permanent")
        self.assertIn("ghost", errors[-1]["payload"]["message"])
        self.assertTrue((self.inst / "inbox" / "0001.md").is_file())   # this tick failed, the message was not consumed

    def test_cwd_is_workdir(self):
        got = json.loads((self.inst / "local" / "adapter-cwd.json").read_text(encoding="utf-8"))
        self.assertEqual(got["cwd"], str(self.tmp / "app"))


if __name__ == "__main__":
    unittest.main()
