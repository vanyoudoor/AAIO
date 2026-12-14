"""The runtime's first tick after a switch: the void mark, continuing with the original words, and relaying after an interruption between steps."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("step_switch_test", REPO / "instance" / "runtime" / "run.py")
STEP = importlib.util.module_from_spec(spec)
spec.loader.exec_module(STEP)


class AdapterSwitch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.inst = Path(tmp.name) / ".aaio"
        self.local = self.inst / "local"
        self.local.mkdir(parents=True)
        self.inbox = self.inst / "inbox"
        self.read = self.inbox / "read"
        self.read.mkdir(parents=True)
        for name in ("kill_orphans", "deliver_outbox", "settle_status", "take_lock"):
            ctx = mock.patch.object(STEP, name)
            ctx.start()
            self.addCleanup(ctx.stop)

    def log(self):
        log = STEP.Log(self.inst)
        self.addCleanup(log.conn.close)
        return log

    def ticket(self, sid):
        self.marker = self.inst / STEP.SWITCH_MARKER
        self.marker.write_text(json.dumps({"id": "switch-id", "session": sid}))

    def run_turn(self, expected="ok"):
        def called(inst, log):
            # The normal call_adapter is covered by the real integration regression; this checks the wake handover.
            (inst / STEP.INFLIGHT).unlink(missing_ok=True)
            log.append("assistant_message", {"blocks": [{"kind": "text", "text": "ok"}]})
            return "ok"
        with mock.patch.object(STEP, "call_adapter", side_effect=called) as call:
            self.assertEqual(STEP.run(self.inst), expected)
            self.assertEqual(call.call_count, int(expected == "ok"))

    def old_error(self):
        old = self.log()
        wake = old.append("user_message", {"text": "old", "files": ["old.md"], "attempt": 5})
        old.append("error", {"class": "permanent", "message": "old model unavailable"})
        (self.read / "old.md").write_text("old")
        self.ticket(old.sid)
        return old, wake

    def test_cancelled_round_does_not_wake_or_get_carried(self):
        old, wake = self.old_error()
        (self.inst / STEP.CANCELLED).write_text(json.dumps({"session": old.sid, "seq": wake["seq"]}))
        (self.inbox / "muted.md").write_text("budget: 0\n\nA message already stopped.\n")
        self.run_turn("idle")
        self.assertEqual(self.log().sid, old.sid)
        self.assertTrue(self.marker.exists())
        (self.inbox / "new.md").write_text("new task\n")
        self.run_turn()
        new = self.log()
        self.assertNotEqual(new.sid, old.sid)
        self.assertEqual(new.events[0]["payload"]["files"], ["new.md"])
        self.assertNotIn("unfinished", new.events[0]["payload"])
        self.assertFalse(self.marker.exists())

    def test_recover_after_pointer_switch_before_first_wake(self):
        old, _ = self.old_error()
        old.switch("adapter or config switched")  # interrupted after this step: pointer changed, wake not written yet.
        sid = old.sid
        self.run_turn()
        resumed = self.log()
        self.assertEqual(resumed.sid, sid)
        self.assertEqual(resumed.events[0]["payload"]["unfinished"], ["old.md"])
        self.assertFalse(self.marker.exists())

    def test_recover_after_wake_written_without_duplicate(self):
        old, _ = self.old_error()
        old.switch("adapter or config switched")
        old.append("user_message", {"text": "new", "files": [], "unfinished": ["old.md"],
                                    "attempt": 0, "harness_switch": "switch-id"})
        self.run_turn()
        self.assertEqual([e["type"] for e in self.log().events], ["user_message", "assistant_message"])
        self.assertFalse(self.marker.exists())

    def test_chatbot_replays_original_text_once_even_if_some_files_still_present(self):
        old = self.log()
        old.append("user_message", {"text": "original A\n\noriginal B", "files": ["a.md", "b.md"], "attempt": 0})
        self.ticket(old.sid)
        (self.inst / STEP.ROLE_POINTER).write_text("chatbot\n")
        (self.inst / STEP.INFLIGHT).write_text("1\n")
        (self.read / "a.md").write_text("original A")
        (self.inbox / "b.md").write_text("original B")
        (self.inbox / "c.md").write_text("new message C")
        self.run_turn()
        text = self.log().events[0]["payload"]["text"]
        self.assertEqual(text.count("original A"), 1)
        self.assertEqual(text.count("original B"), 1)
        self.assertEqual(text.count("new message C"), 1)
        self.assertEqual(sorted(p.name for p in self.read.iterdir()), ["a.md", "b.md", "c.md"])


class PlanTurnDirect(unittest.TestCase):
    """plan_turn() can be exercised directly without monkeypatching I/O helpers."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.inst = Path(tmp.name) / ".aaio"
        (self.inst / "local").mkdir(parents=True)
        (self.inst / "inbox" / "read").mkdir(parents=True)

    def test_backoff_plan_returns_explicit_metadata_without_globals(self):
        self.assertFalse(hasattr(STEP, "_BACKOFF"))
        log = STEP.Log(self.inst)
        self.addCleanup(log.conn.close)
        log.append("user_message", {"text": "hi", "files": ["m.md"], "attempt": 0})
        log.append("error", {"class": "transient", "message": "temporary"})
        plan = STEP.plan_turn(self.inst, log)
        self.assertEqual(plan.action, "settle")
        self.assertEqual(plan.verdict[0], "backoff")
        self.assertEqual(plan.backoff["fails"], 1)
        self.assertIn("next_at", plan.backoff)

    def test_fresh_rollover_during_resend_carries_errors_and_unfinished(self):
        log = STEP.Log(self.inst)
        self.addCleanup(log.conn.close)
        log.append("user_message", {"text": "hi", "files": ["done.md"], "attempt": 0})
        log.append("error", {"class": "transient", "message": "temporary"})
        (self.inst / STEP.FRESH).write_text("1\n")
        (self.inst / STEP.INFLIGHT).write_text("1\n")
        plan = STEP.plan_turn(self.inst, log)
        self.assertEqual(plan.action, "call")
        self.assertEqual(plan.wake, 0)
        self.assertEqual(plan.carried, 1)
        self.assertEqual(plan.unfinished, ["done.md"])


if __name__ == "__main__":
    unittest.main()
