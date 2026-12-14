#!/usr/bin/env python3
"""test_codex_cmd.py: how the codex adapter starts `codex exec` and classifies errors. Needs 3.11+."""
import datetime
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path


def _repo_root(start: Path) -> Path:
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
spec = importlib.util.spec_from_file_location("codex_run_under_test", REPO / "adapters" / "codex" / "run.py")
CX = importlib.util.module_from_spec(spec)
spec.loader.exec_module(CX)


class TurnCmd(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AAIO_TEST_CODEX_CMD", None)

    def test_fresh_defaults(self):
        cmd = CX.turn_cmd({}, "", "hello")
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertNotIn("resume", cmd)
        self.assertIn("--json", cmd)
        self.assertIn('sandbox_mode="danger-full-access"', cmd)
        self.assertIn('approval_policy="never"', cmd)
        self.assertEqual(cmd[-1], "hello")

    def test_resume_puts_thread_after_resume(self):
        cmd = CX.turn_cmd({}, "t-1", "p")
        self.assertEqual(cmd[:4], ["codex", "exec", "resume", "t-1"])
        self.assertNotIn("-C", cmd)          # resume accepts neither -C nor -s: use neither
        self.assertNotIn("-s", cmd)

    def test_block_keys(self):
        cmd = CX.turn_cmd({"model": "m1", "reasoning_effort": "low", "profile": "p1",
                           "command": "/opt/codex --x", "extra_args": ["--a"]}, "", "p")
        self.assertEqual(cmd[:3], ["/opt/codex", "--x", "exec"])
        self.assertEqual(cmd[cmd.index("-m") + 1], "m1")
        self.assertIn('model_reasoning_effort="low"', cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "p1")
        self.assertEqual(cmd[-2:], ["--a", "p"])

    def test_bypass(self):
        cmd = CX.turn_cmd({"sandbox": "bypass"}, "", "p")
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        self.assertFalse(any("sandbox_mode" in a for a in cmd))

    def test_codex_home(self):
        self.assertEqual(CX.adapter_env({"codex_home": "/x/y"})["CODEX_HOME"], "/x/y")


class Errors(unittest.TestCase):
    def test_upstream_json_is_unwrapped_and_classified(self):
        raw = '{"error":{"message":"bad model","type":"invalid_request_error"}}'
        self.assertEqual(CX.error_text({"message": raw}), "bad model (invalid_request_error)")
        self.assertEqual(CX.classify(CX.error_text({"message": raw})), "permanent")
        self.assertEqual(CX.classify("stream disconnected"), "transient")

    def test_lost_thread(self):
        self.assertTrue(CX.session_lost(None, "Error: thread/resume failed: no rollout found for thread id x"))
        self.assertFalse(CX.session_lost({"message": "500"}, ""))


class UsageLimit(unittest.TestCase):
    """codex hitting the usage limit writes `local/hold` (reading quota.json first, falling back to parsing the error text)."""

    SAMPLE = ("You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
              "visit https://chatgpt.com/settings/usage to purchase more credits or try again at 8:24 PM.")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.inst = self.tmp / "inst"
        (self.inst / "local").mkdir(parents=True)

    def test_writes_hold_from_quota_json(self):
        now = 1795736000.0
        resets_at = 1795742665
        (self.inst / "local" / "quota.json").write_text(json.dumps({
            "source": "codex", "ts": now - 10,
            "windows": [
                {"name": "five_hour", "utilization": 1.0, "resets_at": resets_at},
                {"name": "seven_day", "utilization": 0.46, "resets_at": resets_at + 86400},
            ],
        }), encoding="utf-8")
        err = CX.note_limit(self.inst, {"class": "transient", "message": self.SAMPLE}, now=now)
        hold = json.loads((self.inst / "local" / "hold").read_text(encoding="utf-8"))
        self.assertEqual(hold["until"], resets_at + CX.LIMIT_MARGIN_SECONDS)
        self.assertIn("5 hours", hold["reason"])
        self.assertIn("codex usage limit (5 hours)", err["message"])

    def test_falls_back_to_try_again_at_text(self):
        base = datetime.datetime(2026, 11, 26, 18, 30, 0).astimezone()
        now = base.timestamp()
        err = CX.note_limit(self.inst, {"class": "transient", "message": self.SAMPLE}, now=now)
        hold = json.loads((self.inst / "local" / "hold").read_text(encoding="utf-8"))
        want = base.replace(hour=20, minute=24).timestamp() + CX.LIMIT_MARGIN_SECONDS
        self.assertEqual(hold["until"], want)
        self.assertIn("codex usage limit", err["message"])

    def test_falls_back_to_try_again_in_text(self):
        now = 1795736000.0
        msg = "You've hit your usage limit. Please try again in 30 minutes."
        CX.note_limit(self.inst, {"class": "transient", "message": msg}, now=now)
        hold = json.loads((self.inst / "local" / "hold").read_text(encoding="utf-8"))
        self.assertEqual(hold["until"], now + 30 * 60 + CX.LIMIT_MARGIN_SECONDS)

    def test_non_limit_error_does_not_hold(self):
        now = 1795736000.0
        (self.inst / "local" / "quota.json").write_text(json.dumps({
            "source": "codex", "ts": now,
            "windows": [{"name": "five_hour", "utilization": 1.0, "resets_at": int(now + 3600)}],
        }), encoding="utf-8")
        orig = {"class": "transient", "message": "stream disconnected"}
        self.assertEqual(CX.note_limit(self.inst, orig, now=now), orig)
        self.assertFalse((self.inst / "local" / "hold").exists())

    def test_expired_quota_without_text_time_does_not_hold(self):
        now = 1795736000.0
        (self.inst / "local" / "quota.json").write_text(json.dumps({
            "source": "codex", "ts": now - 7200,
            "windows": [{"name": "five_hour", "utilization": 1.0, "resets_at": int(now - 60)}],
        }), encoding="utf-8")
        orig = {"class": "transient", "message": "You've hit your usage limit."}
        self.assertEqual(CX.note_limit(self.inst, orig, now=now), orig)
        self.assertFalse((self.inst / "local" / "hold").exists())

    def test_turn_prompt_finds_user_message_past_many_events(self):
        """after a turn exceeds 8 events, a retry (resend) still feeds this turn's original user_message (now
        picked by the runtime and passed on stdin)."""
        import importlib.util
        sp = importlib.util.spec_from_file_location("adapter_run_prompt", REPO / "instance" / "runtime" / "run.py")
        AD = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(AD)
        events = [{"type": "user_message", "payload": {"text": "original chat text", "files": ["a.md"]}}]
        events += [{"type": "assistant_message", "payload": {"blocks": [{"kind": "text", "text": f"m{i}"}]}}
                   for i in range(2, 25)]
        events.append({"type": "error", "payload": {"class": "transient", "message": "err"}})
        self.assertEqual(AD.turn_prompt(events), "original chat text")
        line = AD.turn_input(events)
        self.assertEqual(CX.wake_text(io.TextIOWrapper(io.BytesIO(line), encoding="utf-8")), "original chat text")


if __name__ == "__main__":
    unittest.main()
