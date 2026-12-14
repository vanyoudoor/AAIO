#!/usr/bin/env python3
"""test_ops.py: `ops.py`: stop sets the budget of the current batch to 0, fresh writes a mark. Needs 3.11+."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

# This tests the view "outside the namespace"; an instance running tests itself (inside its PID namespace) carries this flag,
# and ops.py seeing it would ask watch to stop instead; that path is not what this wants.
os.environ.pop("AAIO_IN_NAMESPACE", None)

def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
sys.path.insert(0, str(REPO / "instance"))
sys.path.insert(0, str(REPO / "instance" / "runtime"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OPS = load("ops_under_test", REPO / "instance" / "runtime" / "ops.py")
STEP = load("drv_ops", REPO / "instance" / "runtime" / "run.py")


class MarkStopped(unittest.TestCase):
    """stop adds `stopped:` to stopped messages: as the last header, not moving any other header line."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, text):
        p = self.tmp / "m.md"
        p.write_text(text, encoding="utf-8")
        return p

    def test_goes_last_in_the_head_and_moves_nothing(self):
        before = "to: w1\nbudget: 0\nfrom: boss\ntype: goal\nre: 0001.md\n\nfirst body line\nnote: this is body\n"
        p = self.write(before)
        self.assertTrue(OPS.mark_stopped(p))
        lines = p.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[:5], before.splitlines()[:5])          # the original headers, same lines, same places
        self.assertRegex(lines[5], r"^stopped: \d{4}-\d\d-\d\d \d\d:\d\d$")
        self.assertEqual(lines[6:], ["", "first body line", "note: this is body"])   # blank line and body unchanged
        self.assertTrue(p.read_text(encoding="utf-8").endswith("\n"))

    def test_other_parsers_still_read_the_head(self):
        p = self.write("to: w1\nbudget: 0\nfrom: boss\ntype: goal\n\nbody\n")
        OPS.mark_stopped(p)
        text = p.read_text(encoding="utf-8")
        self.assertEqual(STEP.message_budget(p), 0)                   # ③ reads budget
        deliver = load("deliver_ops", REPO / "instance" / "runtime" / "deliver.py")
        for key, want in (("to", "w1"), ("budget", "0"), ("from", "boss"), ("type", "goal")):
            self.assertEqual(deliver.field(text, key), want)          # the delivery side looks up by key

    def test_idempotent(self):
        p = self.write("to: w1\nbudget: 0\n\nx\n")
        self.assertTrue(OPS.mark_stopped(p))
        once = p.read_text(encoding="utf-8")
        self.assertFalse(OPS.mark_stopped(p))
        self.assertEqual(p.read_text(encoding="utf-8"), once)

    def test_bare_message_after_set_budget(self):
        p = self.write("no message header\n")
        OPS.set_budget(p, 0)                                          # first there is a budget: 0 line
        self.assertTrue(OPS.mark_stopped(p))
        lines = p.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "budget: 0")
        self.assertTrue(lines[1].startswith("stopped: "))
        self.assertEqual(lines[2], "no message header")

    def test_no_head_at_all_is_left_alone(self):
        p = self.write("no message header\n")
        self.assertFalse(OPS.mark_stopped(p))
        self.assertEqual(p.read_text(encoding="utf-8"), "no message header\n")


class Logs(unittest.TestCase):
    """`ops.py logs`: text as is; wakes / thinking / tools folded into one line; `--raw` all as is; startup tokens masked."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.inst = self.tmp / "inst"
        (self.inst / "local").mkdir(parents=True)
        log = STEP.Log(self.inst)
        think = {"kind": "thinking", "provider": "claude", "model": "",
                 "opaque_b64": __import__("base64").b64encode("look at inbox first".encode()).decode()}
        log.append("user_message", {"text": "key:abcd-1234-ef56, read IDENTITY.", "files": ["0001.md"], "attempt": 0})
        log.append("assistant_message", {"blocks": [{"kind": "text", "text": "words from turn one"}]})
        log.append("user_message", {"text": "New messages in inbox.", "files": ["0002.md", "0003.md"], "attempt": 0})
        log.append("assistant_message", {"blocks": [
            think, {"kind": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]})
        log.append("tool_result", {"tool_use_id": "t1", "inline": "a.txt\nb.txt", "is_error": False, "name": "Bash"})
        log.append("assistant_message", {"blocks": [
            {"kind": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "a.txt"}}]})
        log.append("tool_result", {"tool_use_id": "t2", "inline": "no such file", "is_error": True, "name": "Read"})
        log.append("assistant_message", {"blocks": [{"kind": "text", "text": "turn two:\ntwo body lines"}],
                                         "usage": {"prompt_tokens": 123456, "completion_tokens": 9,
                                                   "total_tokens": 123465}})
        log.append("error", {"class": "transient", "message": "upstream dropped\nsecond-line detail"})

    def lines(self, rounds, raw=False):
        _sid, events = OPS.read_tail(self.inst, rounds)
        return OPS.render_logs(events, raw)

    def test_default_folds_everything_but_the_text(self):
        out = self.lines(1)
        body = [line.split("] ", 1)[1] for line in out]
        self.assertEqual(body, ["← wake: 0002.md, 0003.md",
                                "· thinking ×1 · tools ×2 (Bash 1, Read 1), 1 failed",
                                "turn two:\ntwo body lines",                      # text as is (multiple lines not cut)
                                "! error (transient): upstream dropped"])          # errors keep only the first line

    def test_n_counts_rounds_from_the_last_wake(self):
        self.assertTrue(self.lines(1)[0].endswith("← wake: 0002.md, 0003.md"))
        two = self.lines(2)
        self.assertTrue(two[0].endswith("← wake: 0001.md"))
        self.assertIn("words from turn one", two[1])
        self.assertEqual(self.lines(99), two)                              # asking for more than exists: gives what there is

    def test_raw_gives_everything_verbatim(self):
        text = "\n".join(self.lines(1, raw=True))
        for piece in ("New messages in inbox.", "(thinking) look at inbox first", '→ Bash {"command": "ls"}',
                      "✓ Bash: a.txt\nb.txt", "✗ Read: no such file", "second-line detail"):
            self.assertIn(piece, text)
        self.assertNotIn("tools ×", text)

    def test_startup_key_is_never_shown(self):
        for raw in (False, True):
            self.assertNotIn("abcd-1234-ef56", "\n".join(self.lines(2, raw=raw)))
        _sid, events = OPS.read_tail(self.inst, 2)
        self.assertNotIn("abcd-1234-ef56", json.dumps(events, ensure_ascii=False))   # --json uses the same data
        self.assertIn("key:(hidden)", "\n".join(self.lines(2, raw=True)))

    def test_context_reading_comes_from_the_log(self):
        (self.inst / "local" / "session").read_text(encoding="utf-8")        # the conversation pointer exists (created by Log)
        self.assertEqual(OPS.roster.context_tokens(self.inst), 123456)
        self.assertEqual(OPS.roster.kilo(123456), "123k")
        self.assertEqual(OPS.roster.kilo(26282), "26k")
        self.assertEqual(OPS.roster.kilo(640), "<1k")

    # ── a conversation replaced at the next wake: the roster's context shows 0 ──

    def age_log(self, minutes: float) -> None:
        import sqlite3
        conn = sqlite3.connect(self.inst / "local" / "events.db")
        conn.execute("UPDATE events SET ts = ts - ?", (int(minutes * 60),))
        conn.commit()
        conn.close()

    def context_shown(self):
        return OPS.roster.state_of(self.inst)["context_tokens"]

    def test_live_conversation_keeps_its_reading(self):
        self.age_log(10)
        self.assertFalse(OPS.roster.session_expired(self.inst))
        self.assertEqual(self.context_shown(), 123456)

    def test_past_ttl_reads_zero(self):
        self.age_log(51)                                                  # default TTL 50 minutes
        self.assertTrue(OPS.roster.session_expired(self.inst))
        self.assertEqual(self.context_shown(), 0)
        self.assertEqual(OPS.roster.context_tokens(self.inst), 123456)    # the number in the log is unchanged, just no longer counted
        row = {"name": "x", "path": "", "role": "worker", "me": False, "exists": True, "head": False,
               **OPS.roster.state_of(self.inst)}
        self.assertTrue(OPS.roster.describe(row).endswith("· context 0"), OPS.roster.describe(row))

    def test_ttl_comes_from_the_instances_runtime(self):
        (self.inst / "runtime").mkdir()
        (self.inst / "runtime" / "run.py").write_text("SESSION_TTL_MINUTES = 5    # shortened\n", encoding="utf-8")
        self.age_log(6)
        self.assertEqual(self.context_shown(), 0)

    def test_fresh_reads_zero(self):
        (self.inst / "local" / "fresh").write_text("", encoding="utf-8")
        self.assertEqual(self.context_shown(), 0)

    def test_retired_reads_zero(self):
        STEP.Log(self.inst).append("user_note", {"kind": "retired", "next": "x", "text": "retired"})
        self.assertEqual(self.context_shown(), 0)

    def test_running_round_is_not_zeroed(self):
        """No conversation switch halfway through a turn: however long tools run, it stays in the old conversation."""
        self.age_log(51)
        (self.inst / "local" / "status.json").write_text('{"state": "request", "ts": 0}', encoding="utf-8")
        with mock.patch.object(OPS.roster, "really_running", return_value=True):
            self.assertEqual(self.context_shown(), 123456)

    def test_kilo_zero(self):
        self.assertEqual(OPS.roster.kilo(0), "0")

    def test_no_conversation_yet(self):
        empty = self.tmp / "empty"
        (empty / "local").mkdir(parents=True)
        self.assertEqual(OPS.read_tail(empty, 3), ("", []))
        self.assertEqual(OPS.roster.context_tokens(empty), 0)              # conversation still empty: 0 (like the observer)


class StrictTtl(unittest.TestCase):
    """Switching conversations depends only on TTL / fresh: retries after errors and resumes after kills alike."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.inst = self.tmp / "inst"
        for d in ("local", "inbox"):
            (self.inst / d).mkdir(parents=True)
        (self.inst / "IDENTITY.md").write_text("x", encoding="utf-8")
        (self.inst / "inbox" / "0001.md").write_text("to: a\n\na task\n", encoding="utf-8")
        self.calls = 0
        for name, value in (("RETRY_UNIT_SECONDS", 0.0), ("deliver_outbox", lambda inst: None),
                            ("call_adapter", self.fake_adapter)):
            self.addCleanup(setattr, STEP, name, getattr(STEP, name))
            setattr(STEP, name, value)
        self.addCleanup(setattr, STEP, "SESSION_TTL_MINUTES", STEP.SESSION_TTL_MINUTES)

    def fake_adapter(self, inst, log):
        self.calls += 1
        return "ok"

    def failed_twice(self):
        log = STEP.Log(self.inst)
        log.append("user_message", {"text": "New messages in inbox.", "files": ["0001.md"], "attempt": 0})
        log.append("error", {"class": "transient", "message": "dropped"})
        log.append("error", {"class": "transient", "message": "dropped again"})
        return log.sid

    def wakes(self):
        return [e for e in STEP.Log(self.inst).events if e["type"] == "user_message" and "files" in e["payload"]]

    def test_retry_within_ttl_stays_in_the_conversation(self):
        sid = self.failed_twice()
        self.assertEqual(STEP.run(self.inst), "ok")
        self.assertEqual((self.calls, STEP.Log(self.inst).sid), (1, sid))     # resend: same conversation
        self.assertEqual(len(self.wakes()), 1)                                # no extra wake written

    def test_retry_after_ttl_switches_and_carries_the_count(self):
        sid = self.failed_twice()
        STEP.SESSION_TTL_MINUTES = -1                                         # the conversation counts as expired
        self.assertEqual(STEP.run(self.inst), "ok")
        log = STEP.Log(self.inst)
        self.assertNotEqual(log.sid, sid)                                     # switched to a new conversation
        self.assertEqual([e["type"] for e in log.events], ["user_message"])
        first = log.events[0]["payload"]
        self.assertEqual((first["files"], first["attempt"], first["carried"]), (["0001.md"], 0, 2))
        self.assertEqual(self.calls, 1)

    def test_carried_errors_keep_counting_toward_stalled(self):
        events = [{"type": "user_message", "ts": 0, "payload": {"files": ["0001.md"], "attempt": 0, "carried": 5}},
                  {"type": "error", "ts": 0, "payload": {"class": "transient", "message": "still dropped"}}]
        self.assertEqual(STEP.consecutive_errors(events), 6)
        self.assertEqual(STEP.decide(self.inst, events)[0], "stalled")         # 5 backoff steps used up: stall, not counted from the start
        events.insert(1, {"type": "assistant_message", "ts": 0, "payload": {"blocks": []}})
        self.assertEqual(STEP.consecutive_errors(events), 1)                   # it ran in between: not consecutive

    def read_away(self):
        """The model moved the messages away first, as the rules say."""
        (self.inst / "inbox" / "read").mkdir(exist_ok=True)
        (self.inst / "inbox" / "0001.md").rename(self.inst / "inbox" / "read" / "0001.md")

    def test_unfinished_round_survives_the_switch_even_with_an_empty_inbox(self):
        """The batch was already moved away when switching conversations: not dropped; the new conversation's wake names them and work continues."""
        sid = self.failed_twice()
        (self.inst / "local" / "budget").write_text("4\n", encoding="utf-8")
        self.read_away()
        STEP.SESSION_TTL_MINUTES = -1
        self.assertEqual(STEP.run(self.inst), "ok")
        log = STEP.Log(self.inst)
        self.assertNotEqual(log.sid, sid)
        first = log.events[0]["payload"]
        self.assertEqual((first["files"], first["unfinished"], first["carried"]), ([], ["0001.md"], 2))
        self.assertIn("The last turn did not finish", first["text"])
        self.assertIn("0001.md", first["text"])
        self.assertEqual(self.calls, 1)
        self.assertEqual((self.inst / "local" / "budget").read_text(encoding="utf-8"), "4\n")   # the budget carries over from that turn

    def test_unfinished_names_carry_across_a_second_switch(self):
        events = [{"type": "user_message", "seq": 1, "ts": 0,
                   "payload": {"files": ["0002.md"], "unfinished": ["0001.md"], "attempt": 0}}]
        self.assertEqual(STEP.round_files(events[0]), ["0002.md", "0001.md"])

    def test_killed_turn_after_ttl_picks_the_round_up_again(self):
        log = STEP.Log(self.inst)
        log.append("user_message", {"text": "x", "files": ["0001.md"], "attempt": 0})
        (self.inst / "local" / "inflight").write_text("1\n", encoding="utf-8")
        self.read_away()
        STEP.SESSION_TTL_MINUTES = -1
        self.assertEqual(STEP.run(self.inst), "ok")
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.wakes()[-1]["payload"]["unfinished"], ["0001.md"])


class Hold(unittest.TestCase):
    """③ reads the adapter's note (`local/hold`): counts only before due; expired / broken / absurdly distant ones are torn up."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.inst = self.tmp / "inst"
        (self.inst / "local").mkdir(parents=True)
        self.path = self.inst / "local" / "hold"

    def test_future_hold_counts(self):
        until = time.time() + 600
        self.path.write_text(json.dumps({"until": until, "reason": "claude usage limit (5 hours)"}), encoding="utf-8")
        self.assertEqual(STEP.read_hold(self.inst), {"until": until, "reason": "claude usage limit (5 hours)"})
        self.assertTrue(self.path.exists())

    def test_missing_is_none(self):
        self.assertIsNone(STEP.read_hold(self.inst))

    def status_after(self, state):
        STEP.settle_status(self.inst, state)
        return json.loads((self.inst / "local" / "status.json").read_text(encoding="utf-8"))

    def test_error_or_backoff_under_a_hold_shows_as_hold(self):
        """The tick that hit the limit (error) and later ticks still backing off: with a note, show on hold, with the time."""
        until = time.time() + 600
        self.path.write_text(json.dumps({"until": until, "reason": "claude usage limit (5 hours)"}), encoding="utf-8")
        for state in ("error", "backoff", "hold"):
            status = self.status_after(state)
            self.assertEqual((status["state"], status["until"], status["reason"]),
                             ("hold", until, "claude usage limit (5 hours)"), state)
        self.assertEqual(self.status_after("ok")["state"], "ok")          # other states are unaffected by the note
        self.assertEqual(self.status_after("stalled")["state"], "stalled")

    def test_without_a_hold_states_are_written_as_they_are(self):
        for state in ("error", "backoff", "idle"):
            self.assertEqual(self.status_after(state), {"state": state, "ts": mock.ANY, "since": mock.ANY})
        self.path.write_text(json.dumps({"until": time.time() - 1}), encoding="utf-8")   # an expired note does not count
        self.assertEqual(self.status_after("error")["state"], "error")

    def test_expired_broken_or_absurd_is_torn_up(self):
        for text in (json.dumps({"until": time.time() - 1}), "not JSON", json.dumps({"reason": "no time given"}),
                     json.dumps({"until": "tomorrow"}), json.dumps({"until": time.time() + 30 * 86400})):
            self.path.write_text(text, encoding="utf-8")
            self.assertIsNone(STEP.read_hold(self.inst), text)
            self.assertFalse(self.path.exists(), text)


class SetBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, text):
        p = self.tmp / "m.md"
        p.write_text(text, encoding="utf-8")
        return p

    def test_replaces_existing(self):
        p = self.write("to: w1\nbudget: 3\n\nbody\n")
        self.assertTrue(OPS.set_budget(p, 0))
        self.assertEqual(p.read_text(encoding="utf-8"), "to: w1\nbudget: 0\n\nbody\n")

    def test_inserts_after_to(self):
        p = self.write("to: w1\n\nbody\n")
        self.assertTrue(OPS.set_budget(p, 0))
        self.assertEqual(p.read_text(encoding="utf-8"), "to: w1\nbudget: 0\n\nbody\n")

    def test_same_value_no_change(self):
        p = self.write("to: w1\nbudget: 0\n\nx\n")
        self.assertFalse(OPS.set_budget(p, 0))
        self.assertEqual(p.read_text(encoding="utf-8"), "to: w1\nbudget: 0\n\nx\n")

    def test_no_head_inserts_at_top(self):
        p = self.write("no message header\n")
        self.assertTrue(OPS.set_budget(p, 0))
        self.assertEqual(p.read_text(encoding="utf-8"), "budget: 0\nno message header\n")


class StopAndFresh(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.inst = self.tmp / "inst"
        (self.inst / "local").mkdir(parents=True)
        (self.inst / "inbox").mkdir()

    def log_with_batch(self, files):
        log = STEP.Log(self.inst)
        log.append("user_message", {"text": "do some work", "files": files})
        return log

    def test_zero_batch_only_touches_the_current_batch(self):
        self.log_with_batch(["a.md", "b.md"])
        (self.inst / "inbox" / "a.md").write_text("to: w1\nbudget: 5\n\nx\n", encoding="utf-8")
        (self.inst / "inbox" / "b.md").write_text("to: w1\n\nx\n", encoding="utf-8")
        (self.inst / "inbox" / "z.md").write_text("to: w1\nbudget: 5\n\nsomething else\n", encoding="utf-8")
        n = OPS.zero_batch(self.inst)
        self.assertEqual(n, 2)
        self.assertIn("budget: 0", (self.inst / "inbox" / "a.md").read_text(encoding="utf-8"))
        self.assertIn("budget: 0", (self.inst / "inbox" / "b.md").read_text(encoding="utf-8"))
        self.assertIn("stopped: ", (self.inst / "inbox" / "a.md").read_text(encoding="utf-8"))   # marked "stopped"
        self.assertIn("budget: 5", (self.inst / "inbox" / "z.md").read_text(encoding="utf-8"))  # not in this batch, untouched

    def test_current_batch_from_last_wake(self):
        log = self.log_with_batch(["a.md"])
        log.append("assistant_message", {"blocks": [{"kind": "text", "text": "ok"}]})
        log.append("user_message", {"text": "another batch", "files": ["c.md"]})
        self.assertEqual(OPS.current_batch(self.inst), ["c.md"])

    def test_stop_mutes_what_is_still_in_the_outbox(self):
        """Stop: budgets of everything in outbox not yet sent (timed ones included) become 0: still delivered, but waking no one."""
        outbox = self.inst / "outbox"
        outbox.mkdir(exist_ok=True)
        (outbox / "later.md").write_text("to: w1\nafter: 30\n\ncome back and look\n", encoding="utf-8")
        (outbox / "now.md").write_text("to: boss\nbudget: 3\n\nreceipt\n", encoding="utf-8")
        (outbox / ".half.tmp").write_text("half written\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            result = OPS.do_stop(self.inst)
        self.assertEqual(result["outbox_zeroed"], 2)
        self.assertEqual((outbox / "later.md").read_text(encoding="utf-8"), "to: w1\nbudget: 0\nafter: 30\n\ncome back and look\n")
        self.assertEqual((outbox / "now.md").read_text(encoding="utf-8"), "to: boss\nbudget: 0\n\nreceipt\n")
        self.assertEqual((outbox / ".half.tmp").read_text(encoding="utf-8"), "half written\n")

    def test_only_the_head_block_counts(self):
        """Message headers = the consecutive `key: value` lines at the top: a `budget: 0` in the body does not count, for ③ and `set_budget` alike."""
        p = self.inst / "inbox" / "0009.md"
        p.write_text("to: w1\nbudget: 2\n\nthe body has a line too:\nbudget: 0\n", encoding="utf-8")
        self.assertEqual(STEP.message_budget(p), 2)
        self.assertTrue(OPS.set_budget(p, 0))
        self.assertEqual(p.read_text(encoding="utf-8"), "to: w1\nbudget: 0\n\nthe body has a line too:\nbudget: 0\n")
        q = self.inst / "inbox" / "0010.md"
        q.write_text("to: w1\n\nbudget: 0\n", encoding="utf-8")       # not in the headers = counts as 1, wakes
        self.assertEqual(STEP.message_budget(q), 1)

    def test_fresh_writes_marker(self):
        self.assertFalse((self.inst / "local" / "fresh").exists())
        OPS.do_fresh(self.inst)
        self.assertTrue((self.inst / "local" / "fresh").is_file())

    def test_error_of_a_stopped_round_is_not_resent(self):
        """The error left by a stopped turn is not resent: based on the "this turn is void" mark stop leaves."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "0001.md").write_text("to: w1\nbudget: 3\n\nx\n", encoding="utf-8")
        log.append("error", {"class": "transient", "message": "the adapter gave no result"})
        with contextlib.redirect_stdout(io.StringIO()):
            OPS.do_stop(self.inst)
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("idle", None))

    def test_stop_cancels_long_round_with_many_events(self):
        """A turn with more than 20 events errors into backoff: stop still finds that wake, writes cancelled and stops the backoff."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "0001.md").write_text("to: w1\nbudget: 3\n\nx\n", encoding="utf-8")
        for i in range(40):
            log.append("assistant_message", {"blocks": [{"kind": "text", "text": f"step {i}"}]})
        log.append("error", {"class": "transient", "message": "You’ve hit your usage limit."})
        with contextlib.redirect_stdout(io.StringIO()):
            result = OPS.do_stop(self.inst)
        self.assertEqual(result["budget_zeroed"], 1)
        self.assertTrue((self.inst / "local" / "cancelled").is_file())
        self.assertIn("stopped:", (self.inst / "inbox" / "0001.md").read_text(encoding="utf-8"))
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("idle", None))

    def test_a_stopped_error_still_wakes_on_a_new_message(self):
        """Stopped after an error: this turn's error is not resent, but a new message in inbox still wakes it."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "0001.md").write_text("to: w1\nbudget: 3\n\nx\n", encoding="utf-8")
        log.append("error", {"class": "transient", "message": "hit the usage limit"})
        with contextlib.redirect_stdout(io.StringIO()):
            OPS.do_stop(self.inst)
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("idle", None))
        (self.inst / "inbox" / "0002.md").write_text("to: w1\nbudget: 3\n\nnew task\n", encoding="utf-8")
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("wake", 0, []))

    def test_stop_runs_the_abort_note(self):
        """After killing processes, stop runs the cleanup notes the adapter left and deletes them; broken notes are just deleted."""
        code = "import os, pathlib; pathlib.Path(os.environ['AAIO_INST'], 'aborted').write_text(os.environ['AAIO_SESSION'])"
        (self.inst / "local" / "pi.abort").write_text(json.dumps(
            {"argv": [sys.executable, "-c", code], "env": {"AAIO_INST": str(self.inst), "AAIO_SESSION": "s1"}}),
            encoding="utf-8")
        (self.inst / "local" / "bad.abort").write_text("not JSON", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            result = OPS.do_stop(self.inst)
        self.assertEqual((self.inst / "aborted").read_text(encoding="utf-8"), "s1")
        self.assertEqual(result["aborted"], ["pi.abort"])
        self.assertEqual(list((self.inst / "local").glob("*.abort")), [])

    def test_leftover_abort_note_is_run_at_the_next_beat(self):
        """After the runtime itself was killed / the machine shut down: kill_orphans at the start of the next tick cleans up."""
        code = "import pathlib, sys; pathlib.Path(sys.argv[1], 'aborted').write_text('x')"
        (self.inst / "local" / "pi.abort").write_text(json.dumps(
            {"argv": [sys.executable, "-c", code, str(self.inst)]}), encoding="utf-8")
        STEP.kill_orphans(self.inst)
        self.assertTrue((self.inst / "aborted").is_file())
        self.assertFalse((self.inst / "local" / "pi.abort").exists())
        self.assertIn("pi.abort", (self.inst / "local" / "abort.err").read_text(encoding="utf-8"))

    def test_stop_clears_the_hold(self):
        """stop returns to idle in one go: also clears the adapter's hold note, no more waiting for the usage limit to recover."""
        (self.inst / "local" / "hold").write_text(
            json.dumps({"until": time.time() + 3 * 86400, "reason": "7-day usage limit"}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            result = OPS.do_stop(self.inst)
        self.assertFalse((self.inst / "local" / "hold").exists())
        self.assertTrue(result["hold_cleared"])

    def test_stop_mutes_an_error_note_written_during_the_round(self):
        """A delivery failed in this turn and ③ wrote a waking ERROR.md (not in this batch): after stop it must not wake the instance again."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "read").mkdir()
        (self.inst / "inbox" / "read" / "0001.md").write_text("to: w1\n\nx\n", encoding="utf-8")
        log.append("assistant_message", {"blocks": [{"kind": "text", "text": "done"}]})
        STEP.report_error(self.inst, "# Message not delivered\n")                    # wake=True: wakes
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("wake", 0, []))
        with contextlib.redirect_stdout(io.StringIO()):
            result = OPS.do_stop(self.inst)
        self.assertTrue(result["error_note_muted"])
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("idle", None))
        text = (self.inst / "inbox" / "ERROR.md").read_text(encoding="utf-8")
        self.assertIn("# Message not delivered", text)                                # the explanation stays, it just does not wake
        self.assertEqual(STEP.message_budget(self.inst / "inbox" / "ERROR.md"), 0)

    def test_stop_mutes_what_was_already_waiting_in_the_inbox(self):
        """Messages queued before stop (beyond this batch) do not wake either; only those arriving after stop do."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "0001.md").write_text("to: w1\nbudget: 3\n\nx\n", encoding="utf-8")
        log.append("error", {"class": "transient", "message": "hit the usage limit"})
        (self.inst / "local" / "hold").write_text(
            json.dumps({"until": time.time() + 3600, "reason": "limit"}), encoding="utf-8")
        (self.inst / "inbox" / "0002.md").write_text("from: b\nbudget: 3\n\narrived while on hold\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            result = OPS.do_stop(self.inst)
        self.assertEqual(result["pending_zeroed"], 1)
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("idle", None))
        text = (self.inst / "inbox" / "0002.md").read_text(encoding="utf-8")
        self.assertIn("budget: 0", text)
        self.assertNotIn("stopped:", text)              # never started: not marked "stopped"
        (self.inst / "inbox" / "0003.md").write_text("from: b\nbudget: 3\n\narrived after stop\n", encoding="utf-8")
        self.assertEqual(STEP.decide(self.inst, STEP.Log(self.inst).events), ("wake", 0, []))

    def test_stop_json_is_a_single_line(self):
        """`stop --json` prints just one line of JSON: watch reads the last line when stopping on someone's behalf (hold / outbox hints used to follow it and break the read)."""
        (self.inst / "local" / "hold").write_text(json.dumps({"until": time.time() + 60}), encoding="utf-8")
        (self.inst / "outbox").mkdir(exist_ok=True)
        (self.inst / "outbox" / "x.md").write_text("to: b\n\nhi\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            OPS.do_stop(self.inst, as_json=True)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(json.loads(lines[-1])["hold_cleared"])

    def test_stop_with_nothing_running_writes_idle(self):
        """Stop while not running (backing off / on hold): the state becomes idle at once, without waiting for the next tick."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "0001.md").write_text("to: w1\nbudget: 3\n\nx\n", encoding="utf-8")
        log.append("error", {"class": "transient", "message": "500"})
        STEP.set_status(self.inst, "backoff")
        with contextlib.redirect_stdout(io.StringIO()):
            OPS.do_stop(self.inst)
        state = json.loads((self.inst / "local" / "status.json").read_text(encoding="utf-8"))["state"]
        self.assertEqual(state, "idle")

    def test_a_zeroed_inbox_alone_is_not_a_stop(self):
        """No mark, just no waking messages in inbox: must not count as stopped; that turn still did not finish."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "0001.md").write_text("to: w1\nbudget: 0\n\nx\n", encoding="utf-8")
        log.append("error", {"class": "transient", "message": "dropped"})
        self.assertEqual(STEP.decide(self.inst, log.events), ("backoff", None))

    def test_failed_round_is_retried_after_the_message_was_read_away(self):
        """The reported scenario: the model moved the messages away first and the turn timed out; inbox holds only non-waking notices, and it must still retry."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "read").mkdir()
        (self.inst / "inbox" / "read" / "0001.md").write_text("to: w1\nbudget: 3\n\na long-running task\n", encoding="utf-8")
        log.append("error", {"class": "transient", "message": "the adapter ran past this turn's time limit"})
        STEP.note_error(self.inst, log.events[-1]["payload"], 1, timeout=True)
        self.assertEqual(STEP.wake_files(self.inst), [])                       # nothing waking in inbox
        self.assertEqual(STEP.decide(self.inst, log.events), ("backoff", None))
        with mock.patch.object(STEP, "RETRY_UNIT_SECONDS", 0.0):
            self.assertEqual(STEP.decide(self.inst, log.events), ("resend",))  # resend when due
        for _ in range(len(STEP.RETRY_MINUTES)):
            log.append("error", {"class": "transient", "message": "timed out again"})
        self.assertEqual(STEP.decide(self.inst, log.events)[0], "stalled")     # used up: stall (reported), not quietly idle

    def test_hopeless_errors_stop_at_once(self):
        """Errors retrying cannot fix (permanent; old adapters' limit handled the same): no backoff, no retry, stall at once."""
        for cls in ("permanent", "limit"):
            log = self.log_with_batch(["0001.md"])
            log.append("error", {"class": cls, "message": "the config block is incomplete"})
            state, why = STEP.decide(self.inst, log.events)
            self.assertEqual(state, "stalled", cls)
            self.assertIn("not retried", why)
            self.assertIn("config block is incomplete", why)

    def test_a_cancel_only_covers_its_own_round(self):
        log = self.log_with_batch(["0001.md"])
        self.assertTrue(OPS.cancel_round(self.inst))
        self.assertTrue(STEP.round_cancelled(self.inst, STEP.last_wake(log.events)))
        log.append("user_message", {"text": "next turn", "files": ["0002.md"]})
        self.assertFalse(STEP.round_cancelled(self.inst, STEP.last_wake(log.events)))

    def test_nothing_to_cancel_before_the_first_round(self):
        self.assertFalse(OPS.cancel_round(self.inst))
        self.assertFalse((self.inst / "local" / "cancelled").exists())

    def test_error_with_live_batch_backs_off(self):
        """A real error with the batch still alive (budget > 0): back off as before, not misjudged as idle."""
        log = self.log_with_batch(["0001.md"])
        (self.inst / "inbox" / "0001.md").write_text("to: w1\nbudget: 3\n\nx\n", encoding="utf-8")
        log.append("error", {"class": "transient", "message": "upstream 500"})
        self.assertEqual(STEP.decide(self.inst, log.events), ("backoff", None))

    def test_timeout_note_says_timeout(self):
        """The ERROR.md written for a timeout must say it was a timeout; ordinary failures do not carry that sentence."""
        STEP.note_error(self.inst,
                        {"class": "transient", "message": "the adapter ran past this turn's time limit (1 seconds) and was terminated"},
                        1, timeout=True)
        self.assertIn("timeout", (self.inst / "inbox" / "ERROR.md").read_text(encoding="utf-8"))
        (self.inst / "inbox" / "ERROR.md").unlink()          # simulate the model moving it away
        STEP.note_error(self.inst, {"class": "transient", "message": "upstream 500"}, 1)
        plain = (self.inst / "inbox" / "ERROR.md").read_text(encoding="utf-8")
        self.assertNotIn("timeout", plain, "an ordinary failure should not carry the timeout explanation")

    def test_error_md_appends_not_overwrites(self):
        """ERROR.md is appended: two failures stacked in one file; headers only the first time."""
        STEP.report_error(self.inst, "# first failure\n")
        STEP.report_error(self.inst, "# second failure\n")
        text = (self.inst / "inbox" / "ERROR.md").read_text(encoding="utf-8")
        self.assertIn("first failure", text)
        self.assertIn("second failure", text)
        self.assertEqual(text.count("from: @system"), 1, "headers only once")


# ── interrupting a turn: kill_tree clears the adapter wrapped in a PID namespace as a whole ────────

def _cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""            # process gone, or a zombie (a zombie's cmdline is empty)


def _sleeps(marker: str) -> list:
    return [int(p.name) for p in Path("/proc").iterdir()
            if p.name.isdigit() and _cmdline(int(p.name)).startswith(marker)]


class NamespaceKill(unittest.TestCase):
    """When ③ starts the adapter it wraps it in a PID namespace: kill that wrapper and the whole tree inside goes.

    "The whole tree" includes grandchildren in their own session inside the adapter (like claude's Bash tool, out of the process group's reach):
    exactly where P1 left claude processes behind.
    """

    def _cleanup(self, proc):
        try:
            OPS.kill_tree(proc.pid)
        except Exception:
            pass

    def test_kill_tree_tears_down_namespace(self):
        prefix = STEP.namespace_prefix()
        if not prefix:
            self.skipTest("this machine cannot create PID namespaces (unprivileged user namespaces off?)")
        code = ("import subprocess, time;"
                "subprocess.Popen(['sleep', '987654']);"           # same group as PID 1
                "subprocess.Popen(['setsid', 'sleep', '987655']);"  # own session, out of the process group's reach
                "time.sleep(300)")
        proc = subprocess.Popen(prefix + [sys.executable, "-c", code], start_new_session=True)
        self.addCleanup(self._cleanup, proc)
        deadline = time.time() + 10
        while time.time() < deadline and len(_sleeps("sleep 98765")) < 2:
            time.sleep(0.1)
        self.assertGreaterEqual(len(_sleeps("sleep 98765")), 2, "the two sleeps in the namespace did not start")
        OPS.kill_tree(proc.pid)
        proc.wait(timeout=10)                                   # reap it so Popen does not hang around
        self.assertEqual(_sleeps("sleep 98765"), [],
                         "grandchildren in the namespace should be cleared too (including the one in its own session)")


class Scan(unittest.TestCase):
    """`ops.py scan on|off`: a manager switches waking for its own group (replaces the global registry.py)."""

    def setUp(self):
        self.inst = Path(tempfile.mkdtemp()) / ".aaio"
        self.inst.mkdir()
        self.addCleanup(shutil.rmtree, self.inst.parent, ignore_errors=True)
        self.table = self.inst / "registry.toml"
        self.body = '# Registry\n\n[[instance]]\nname = "w1"\npath = "/x/w1/.aaio"\nrole = "worker"\ndescription = "scan = false"\n'

    def scan(self, value):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = OPS.do_scan(self.inst, value, as_json=True)
        self.assertEqual(json.loads(out.getvalue()), result)
        return result

    def test_turns_the_top_line_on_and_off_and_keeps_the_rest(self):
        import tomllib
        self.table.write_text("scan = false\n\n" + self.body, encoding="utf-8")
        self.assertTrue(self.scan("on")["scan"])
        data = tomllib.loads(self.table.read_text(encoding="utf-8"))
        self.assertIs(data["scan"], True)
        self.assertEqual(data["instance"][0]["description"], "scan = false")   # a value that looks like the switch is untouched
        self.scan("off")
        self.assertEqual(self.table.read_text(encoding="utf-8"), "scan = false\n\n" + self.body)

    def test_adds_the_switch_when_missing(self):
        import tomllib
        self.table.write_text(self.body, encoding="utf-8")
        self.scan("on")
        self.assertIs(tomllib.loads(self.table.read_text(encoding="utf-8"))["scan"], True)

    def test_refused_without_a_group_table(self):
        with self.assertRaises(SystemExit) as caught:
            OPS.do_scan(self.inst, "on")
        self.assertIn("scan is for managers", str(caught.exception))

    def test_cli_needs_on_or_off(self):
        for args in (["scan"], ["scan", "maybe"], ["scan", "on", "x"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as caught:
                    OPS.main(["ops.py", *args])
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("usage:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
