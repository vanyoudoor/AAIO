#!/usr/bin/env python3
"""test_pi_cmd.py: how the pi adapter starts pi, folds usage and classifies errors. Needs 3.11+."""
import importlib.util
import os
import unittest
from pathlib import Path


def _repo_root(start: Path) -> Path:
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
spec = importlib.util.spec_from_file_location("pi_run_under_test", REPO / "adapters" / "pi" / "run.py")
PI = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PI)
INST = Path("/tmp/x/.aaio")


class TurnCmd(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AAIO_TEST_PI_CMD", None)

    def test_defaults(self):
        cmd = PI.turn_cmd({}, INST, "abc", "hello")
        self.assertEqual(cmd[0], "pi")                     # the default is upstream pi
        self.assertNotIn("--keep", cmd)
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "json")
        self.assertEqual(cmd[cmd.index("--session-id") + 1], "abc")
        self.assertEqual(cmd[cmd.index("--session-dir") + 1], str(INST / "local" / "pi-sessions"))
        self.assertEqual(cmd[-2:], ["--", "hello"])
        self.assertNotIn("--model", cmd)

    def test_block_keys(self):
        cmd = PI.turn_cmd({"model": "a/b", "thinking": "low", "command": "pi", "extra_args": ["--no-mcp"]},
                          INST, "s", "p")
        self.assertEqual(cmd[0], "pi")
        self.assertEqual(cmd[cmd.index("--model") + 1], "a/b")
        self.assertEqual(cmd[cmd.index("--thinking") + 1], "low")
        self.assertLess(cmd.index("--no-mcp"), cmd.index("--"))

    def test_no_session_and_at_prompt(self):
        cmd = PI.turn_cmd({}, INST, "", "@file look")
        self.assertIn("--no-session", cmd)
        self.assertNotIn("--session-id", cmd)
        self.assertEqual(cmd[-1], " @file look")

    def test_spike_override(self):
        os.environ["AAIO_TEST_PI_CMD"] = "python fake.py"
        try:
            self.assertEqual(PI.turn_cmd({"command": "pi"}, INST, "s", "p")[:2], ["python", "fake.py"])
        finally:
            os.environ.pop("AAIO_TEST_PI_CMD")


class Container(unittest.TestCase):
    """Running in containers: session_dir, exit code 78 (cleanup notes belong to the runtime, see test_ops.py)."""

    def setUp(self):
        os.environ.pop("AAIO_TEST_PI_CMD", None)
        import tempfile, shutil
        self.inst = Path(tempfile.mkdtemp(prefix="pi-abort-"))
        self.addCleanup(shutil.rmtree, self.inst, True)
        (self.inst / "local").mkdir()

    def test_session_dir_key(self):
        cmd = PI.turn_cmd({"session_dir": "/work/.pi-sessions"}, INST, "s", "p")
        self.assertEqual(cmd[cmd.index("--session-dir") + 1], "/work/.pi-sessions")

    def test_exit_78_is_permanent(self):
        t = PI.Translator()
        ok, err = t.outcome(78, "podman socket missing\n")
        self.assertFalse(ok)
        self.assertEqual(err["class"], "permanent")
        self.assertIn("socket", err["message"])
        self.assertEqual(t.outcome(1, "cannot connect")[1]["class"], "transient")


class Usage(unittest.TestCase):
    def test_prompt_is_all_input(self):
        u = PI.usage_of({"input": 17, "output": 108, "cacheRead": 1596, "cacheWrite": 0, "totalTokens": 1721})
        self.assertEqual(u, {"prompt_tokens": 1613, "completion_tokens": 108, "total_tokens": 1721})

    def test_empty(self):
        self.assertEqual(PI.usage_of({"input": 0, "output": 0}), {})
        self.assertEqual(PI.usage_of(None), {})


class Outcome(unittest.TestCase):
    def test_error_stop_rc0_fails(self):
        t = PI.Translator()
        t.last_stop, t.last_error, t.settled = "error", "Connection error.", True
        ok, err = t.outcome(0, "")
        self.assertFalse(ok)
        self.assertEqual(err["class"], "transient")

    def test_unauthorized_is_permanent(self):
        self.assertEqual(PI.classify("401 Unauthorized"), "permanent")
        self.assertEqual(PI.classify("Connection error"), "transient")

    def test_ok_needs_settle(self):
        t = PI.Translator()
        t.last_stop = "stop"
        self.assertFalse(t.outcome(0, "")[0])          # exited without finishing
        t.settled = True
        self.assertTrue(t.outcome(0, "")[0])
        self.assertFalse(t.outcome(1, "boom")[0])


if __name__ == "__main__":
    unittest.main()
