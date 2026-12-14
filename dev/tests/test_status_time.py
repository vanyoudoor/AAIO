#!/usr/bin/env python3
"""test_status_time.py: state times: ③ writes `since` (kept within the same kind), backoff readings; the roster writes "state + how long"."""
import importlib.util
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


def _repo_root(start: Path) -> Path:
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


STEP = load("drv_status_time", REPO / "instance" / "runtime" / "run.py")
R = load("roster_status_time", REPO / "instance" / "runtime" / "roster.py")
O = load("observer_data_status_time", REPO / "observer" / "observer_data.py")


class Since(unittest.TestCase):
    def setUp(self):
        self.inst = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.inst, ignore_errors=True)
        (self.inst / "local").mkdir()

    def status(self):
        return json.loads((self.inst / "local" / "status.json").read_text(encoding="utf-8"))

    def test_same_state_keeps_since(self):
        STEP.set_status(self.inst, "idle")
        first = self.status()["since"]
        time.sleep(0.01)
        STEP.set_status(self.inst, "idle")
        self.assertEqual(self.status()["since"], first)
        self.assertGreater(self.status()["ts"], first)

    def test_ok_then_idle_is_one_group(self):
        STEP.set_status(self.inst, "ok")
        first = self.status()["since"]
        time.sleep(0.01)
        STEP.set_status(self.inst, "idle")
        self.assertEqual(self.status()["since"], first, "idle counts from the end of the last turn")

    def test_error_then_backoff_is_one_group(self):
        STEP.set_status(self.inst, "error")
        first = self.status()["since"]
        time.sleep(0.01)
        STEP.set_status(self.inst, "backoff", fails=1, next_at=first + 60)
        self.assertEqual(self.status()["since"], first, "backoff counts from the moment of the error")

    def test_change_of_group_resets(self):
        STEP.set_status(self.inst, "idle")
        first = self.status()["since"]
        time.sleep(0.01)
        STEP.set_status(self.inst, "busy")
        self.assertGreater(self.status()["since"], first)

    def test_request_always_resets(self):
        STEP.set_status(self.inst, "request")
        first = self.status()["since"]
        time.sleep(0.01)
        STEP.set_status(self.inst, "request")
        self.assertGreater(self.status()["since"], first, "each turn's start resets it")

    def test_old_file_without_since(self):
        (self.inst / "local" / "status.json").write_text(json.dumps({"state": "idle", "ts": 1.0}))
        STEP.set_status(self.inst, "idle")
        self.assertGreater(self.status()["since"], 1.0, "old files without since: count from now, never pass ts off as it")


class BackoffInfo(unittest.TestCase):
    def test_after_errors(self):
        t = 1000.0
        evs = [{"seq": 1, "ts": t, "type": "user_message", "payload": {"text": "w", "files": ["a"], "attempt": 0}},
               {"seq": 2, "ts": t + 1, "type": "error", "payload": {"class": "transient", "message": "x"}},
               {"seq": 3, "ts": t + 2, "type": "error", "payload": {"class": "transient", "message": "x"}}]
        with mock.patch.object(STEP, "RETRY_UNIT_SECONDS", 60.0):
            info = STEP.backoff_info(evs)
        self.assertEqual(info, {"fails": 2, "next_at": t + 2 + STEP.RETRY_MINUTES[1] * 60})

    def test_messages_left_in_inbox(self):
        t = 1000.0
        evs = [{"seq": 1, "ts": t, "type": "user_message", "payload": {"text": "w", "files": ["a"], "attempt": 1}},
               {"seq": 2, "ts": t + 5, "type": "assistant_message", "payload": {"blocks": []}}]
        with mock.patch.object(STEP, "RETRY_UNIT_SECONDS", 60.0):
            self.assertEqual(STEP.backoff_info(evs), {"fails": 2, "next_at": t + 5 + STEP.RETRY_MINUTES[1] * 60})


class Text(unittest.TestCase):
    def row(self, state, **kw):
        return {"state": state, "since": kw.pop("since", None), "last_activity": None,
                "fails": None, "next_at": None, "until": None, **kw}

    def test_idle_says_how_long(self):
        self.assertEqual(R.status_text(self.row("idle", since=time.time() - 3 * 3600 - 5)), "idle 3 h")
        self.assertEqual(R.status_text(self.row("idle", since=time.time() - 5)), "idle <1 min")

    def test_running_has_both_times(self):
        now = time.time()
        text = R.status_text(self.row("request", since=now - 12 * 60 - 1, last_activity=now - 40))
        self.assertEqual(text, "running 12 min · last activity 40 s ago")

    def test_backoff_has_count_and_clock(self):
        text = R.status_text(self.row("backoff", since=time.time() - 30, fails=2, next_at=time.time() + 600))
        self.assertTrue(text.startswith("backing off · attempt 2 · retry at "), text)

    def test_stalled_and_queued(self):
        self.assertEqual(R.status_text(self.row("stalled", since=time.time() - 86400 - 1)), "stalled 1 d")
        self.assertEqual(R.status_text(self.row("busy", since=time.time() - 8 * 60 - 1)), "queued 8 min")

    def test_interrupted_reports_how_long_that_round_ran(self):
        now = time.time()
        text = R.status_text(self.row("interrupted", since=now - 20 * 60, last_activity=now - 8 * 60))
        self.assertEqual(text, "interrupted (that turn ran 12 min)")

    def test_hold_and_unknown_unchanged(self):
        self.assertTrue(R.status_text(self.row("hold", until=time.time() + 3600)).startswith("on hold (until "))
        self.assertEqual(R.status_text(self.row("unknown")), "never run")


class Observer(unittest.TestCase):
    def setUp(self):
        self.inst = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.inst, ignore_errors=True)
        (self.inst / "local").mkdir()

    def test_age_counts_from_since_and_backoff_fields_pass_through(self):
        now = time.time()
        (self.inst / "local" / "status.json").write_text(json.dumps(
            {"state": "backoff", "ts": now, "since": now - 600, "fails": 2, "next_at": now + 60}))
        st = O.instance_state(self.inst, holders=set())
        self.assertGreaterEqual(st["state_age"], 600)
        self.assertEqual((st["since"], st["fails"], st["next_at"]), (now - 600, 2, now + 60))
        self.assertIsNone(st["last_activity"])

    def test_old_file_falls_back_to_ts(self):
        now = time.time()
        (self.inst / "local" / "status.json").write_text(json.dumps({"state": "idle", "ts": now - 30}))
        st = O.instance_state(self.inst, holders=set())
        self.assertEqual(st["since"], now - 30)


if __name__ == "__main__":
    unittest.main()
