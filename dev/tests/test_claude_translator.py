"""The claude adapter's translator: write as soon as `result` arrives; how the three usage numbers are counted. Needs 3.11+."""
import importlib.util
import unittest
from pathlib import Path


def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
spec = importlib.util.spec_from_file_location("claude_run_under_test", REPO / "adapters" / "claude" / "run.py")
RUN = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RUN)


def usage(new, wrote, read, out):
    return {"input_tokens": new, "cache_creation_input_tokens": wrote,
            "cache_read_input_tokens": read, "output_tokens": out}


def say(text, use=None):
    message = {"content": [{"type": "text", "text": text}]}
    if use:
        message["usage"] = use
    return {"type": "assistant", "message": message}


def result(use=None):
    ev = {"type": "result", "subtype": "success", "is_error": False}
    if use:
        ev["usage"] = use
    return ev


class Base(unittest.TestCase):
    def setUp(self):
        self.out = []
        original = RUN.emit_event
        RUN.emit_event = lambda type_, payload: self.out.append((type_, payload))
        self.addCleanup(setattr, RUN, "emit_event", original)
        self.t = RUN.Translator("")


class SettleOnResult(Base):
    def test_reply_lands_when_result_arrives_not_at_exit(self):
        """After result, claude may still hang on, waiting for background tasks: this reply must not be held until the process exits."""
        self.t.feed(say("Started", usage(2, 282, 19942, 5)))
        self.assertEqual(self.out, [])                       # still waiting for its result line
        self.t.feed(result(usage(4, 8831, 31335, 111)))
        self.assertEqual(len(self.out), 1)                   # written as soon as result arrives, nobody called flush()
        self.assertEqual(self.out[0][1]["blocks"][0]["text"], "Started")

    def test_second_segment_gets_its_own_usage(self):
        self.t.feed(say("Started", usage(2, 282, 19942, 5)))
        self.t.feed(result(usage(4, 8831, 31335, 111)))
        self.t.feed(say("The task finished", usage(4, 426, 20224, 3)))
        self.t.feed(result(usage(4, 426, 20224, 27)))
        self.t.flush()                                       # the fallback on exit: nothing to write
        self.assertEqual(len(self.out), 2)
        self.assertEqual(self.out[1][1]["usage"],
                         {"prompt_tokens": 20654, "completion_tokens": 27, "total_tokens": 20681})

    def test_exit_without_result_keeps_only_the_anchor(self):
        """The second segment was killed before its result: written, but not counted with the previous segment's result."""
        self.t.feed(say("Segment one", usage(1, 0, 99, 5)))
        self.t.feed(result(usage(1, 0, 99, 50)))
        self.t.feed(say("Segment two, cut off midway", usage(3, 0, 197, 2)))
        self.t.flush()
        self.assertEqual(self.out[1][1]["usage"], {"prompt_tokens": 200})


class UsageNumbers(Base):
    def test_anchor_is_the_last_request_not_the_sum(self):
        self.t.feed(say("A word before calling a tool", usage(2, 8549, 11393, 16)))
        self.t.feed(say("Started", usage(2, 282, 19942, 5)))
        self.t.feed(result(usage(4, 8831, 31335, 111)))
        self.assertEqual(self.out[0][1]["usage"], {"prompt_tokens": 19944})   # not the last one: only its own anchor
        self.assertEqual(self.out[1][1]["usage"],
                         {"prompt_tokens": 20226,            # the context sent with the last request
                          "completion_tokens": 111,          # output summed over this segment
                          "total_tokens": 40281})            # this segment's real cost = sum of inputs + outputs

    def test_reply_without_its_own_usage_falls_back_to_result_sum(self):
        self.t.feed(say("All done."))
        self.t.feed(result(usage(100, 20, 880, 7)))
        self.assertEqual(self.out[0][1]["usage"],
                         {"prompt_tokens": 1000, "completion_tokens": 7, "total_tokens": 1007})

    def test_no_usage_anywhere_reports_nothing(self):
        self.t.feed(say("All done."))
        self.t.feed(result())
        self.assertNotIn("usage", self.out[0][1])


    def test_running_turn_has_an_anchor_before_result(self):
        """A segment still without its result (a turn running): replies already written carry the input of their own request (the roster has a number while running too)."""
        self.t.feed(say("Look first", usage(3, 0, 5000, 9)))
        self.t.feed(say("Look again", usage(3, 0, 6000, 9)))
        self.assertEqual(len(self.out), 1)
        self.assertEqual(self.out[0][1]["usage"], {"prompt_tokens": 5003})


class UsageLimit(unittest.TestCase):
    """Recognizing usage limits and reading reset times. A real rate_limit_event was never observed, so both paths must work."""
    NOW = 1_800_000_000.0

    def test_structured_rejection(self):
        info = {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": self.NOW + 900}
        self.assertEqual(RUN.usage_limit(info, "any error at all", self.NOW), (True, self.NOW + 900, "five_hour"))

    def test_shape_seen_in_real_transcripts(self):
        """A real limit error from local conversation records (2.1.292): the synthetic reply carries apiErrorParams.rate_limit_info."""
        out = []
        original = RUN.emit_event
        RUN.emit_event = lambda type_, payload: out.append((type_, payload))
        self.addCleanup(setattr, RUN, "emit_event", original)
        t = RUN.Translator("")
        t.feed({"type": "assistant", "error": "rate_limit", "isApiErrorMessage": True, "apiErrorStatus": 429,
                "apiError": "usage_limit_reached",
                "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": self.NOW + 1800,
                                                       "rateLimitType": "five_hour", "overageStatus": "rejected"}},
                "message": {"model": "<synthetic>", "content": [
                    {"type": "text", "text": "You've hit your session limit · resets 6pm (America/New_York)"}]}})
        self.assertEqual(RUN.usage_limit(t.rate_limit, "", self.NOW), (True, self.NOW + 1800, "five_hour"))

    def test_allowed_status_is_not_a_limit(self):
        info = {"status": "allowed_warning", "rateLimitType": "seven_day", "resetsAt": self.NOW + 900,
                "unifiedWindows": {"five_hour": {"utilization": 0.81, "resetsAt": self.NOW + 600}}}
        self.assertEqual(RUN.usage_limit(info, "claude gave no result (the process exited abnormally)", self.NOW), (False, 0.0, ""))

    def test_text_says_limit_and_a_window_is_full(self):
        info = {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 1.0, "resetsAt": self.NOW + 600},
            "seven_day": {"utilization": 0.5, "resetsAt": self.NOW + 90000}}}
        self.assertEqual(RUN.usage_limit(info, "You've hit your session limit", self.NOW),
                         (True, self.NOW + 600, "five_hour"))

    def test_text_only_with_reset_time(self):
        hit, until, window = RUN.usage_limit(None, "You've hit your session limit · resets 6pm (America/New_York)", self.NOW)
        self.assertTrue(hit)
        self.assertEqual(window, "")
        self.assertTrue(self.NOW < until <= self.NOW + 6 * 3600 or until == 0.0)   # trusted only within 6 hours; otherwise 0
        import datetime
        from zoneinfo import ZoneInfo
        if until:
            at = datetime.datetime.fromtimestamp(until, ZoneInfo("America/New_York"))
            self.assertEqual((at.hour, at.minute), (18, 0))

    def test_text_only_without_time_gives_no_reset(self):
        self.assertEqual(RUN.usage_limit(None, "usage limit reached", self.NOW), (True, 0.0, ""))

    def test_unreadable_zone_gives_no_reset(self):
        self.assertEqual(RUN.reset_from_text("limit · resets 6pm (Mars/Olympus)", self.NOW), 0.0)


if __name__ == "__main__":
    unittest.main()


def sub_say(text, parent="toolu_X", use=None):
    ev = say(text, use)
    ev["parent_tool_use_id"] = parent
    return ev


def call(tid, name="Agent"):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": {}}]}}


def started(task="a1", task_type="local_agent", desc="Download 7 papers"):
    return {"type": "system", "subtype": "task_started", "task_id": task, "task_type": task_type,
            "description": desc, "subagent_type": "general-purpose", "session_id": "s1"}


def notified(task="a1", status="completed", tools=3, ms=125000):
    return {"type": "system", "subtype": "task_notification", "task_id": task, "status": status,
            "usage": {"total_tokens": 9000, "tool_uses": tools, "duration_ms": ms}, "session_id": "s1"}


class Subagents(Base):
    """Subagent lines are mixed into the same stream: kept out of the log, one user_note each for start and end."""

    def setUp(self):
        super().setUp()
        self.beats = []
        self.t = RUN.Translator("", beat=lambda: self.beats.append(1),
                                transcript=lambda session, task: f"/x/{session}/agent-{task}.jsonl")

    def test_subagent_lines_never_become_main_events(self):
        self.t.feed(call("toolu_X"))
        self.t.feed(started())
        self.t.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_X", "content": "Async agent launched"}]}})
        self.t.feed(say("Dispatched", usage(1, 0, 21000, 5)))
        self.t.feed(sub_say("Text but no PDFs", use=usage(1, 0, 7600, 5)))
        self.t.feed({"type": "user", "parent_tool_use_id": "toolu_X", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_sub", "content": "x"}]}})
        self.t.feed(result(usage(1, 0, 42000, 10)))
        texts = [b.get("text") for type_, p in self.out if type_ == "assistant_message" for b in p["blocks"]]
        self.assertNotIn("Text but no PDFs", texts)
        self.assertEqual([p["tool_use_id"] for type_, p in self.out if type_ == "tool_result"], ["toolu_X"])
        last = [p for type_, p in self.out if type_ == "assistant_message"][-1]
        self.assertEqual(last["blocks"][0]["text"], "Dispatched")
        self.assertEqual(last["usage"]["prompt_tokens"], 21001)      # the anchor is the main line's, not the subagent's 7601
        self.assertEqual(len(self.beats), 2)

    def test_reply_stored_at_once_while_subagent_runs(self):
        """with a subagent running the main reply is not held; the end note follows it directly."""
        self.t.feed(started())
        self.t.feed(say("Dispatched", usage(1, 0, 21000, 5)))
        self.assertEqual([type_ for type_, _ in self.out], ["user_note", "assistant_message"])
        self.assertEqual(self.out[1][1]["usage"], {"prompt_tokens": 21001})
        self.t.feed(notified())
        self.t.feed(result(usage(1, 0, 42000, 10)))
        self.assertEqual([type_ for type_, _ in self.out], ["user_note", "assistant_message", "user_note"])

    def test_start_and_end_notes(self):
        self.t.feed(call("toolu_X"))
        self.t.feed(started())
        self.t.feed(notified())
        self.assertEqual(len(self.out), 3)  # no waiting for flush or result
        self.t.flush()
        kinds = [type_ for type_, _ in self.out]
        self.assertEqual(kinds, ["assistant_message", "user_note", "user_note"])   # the call is written first, order kept
        start, end = self.out[1][1], self.out[2][1]
        self.assertEqual((start["kind"], start["task"]), ("subagent", "a1"))
        self.assertIn("Subagent started: Download 7 papers", start["text"])
        self.assertIn("Subagent finished: Download 7 papers (completed, 2 min, tools ×3)", end["text"])
        self.assertIn("/x/s1/agent-a1.jsonl", end["text"])

    def test_late_result_usage_carried_to_next_reply(self):
        """the late `result` of a segment whose reply was already stored adds its completion / total to the next reply."""
        self.t.feed(call("toolu_X"))
        self.t.feed(started())
        self.assertEqual([kind for kind, _ in self.out], ["assistant_message", "user_note"])
        self.t.feed(say("Main answer", usage(1, 0, 21000, 5)))
        self.t.feed(sub_say("Child text", use=usage(1, 0, 7000, 5)))
        self.assertEqual([kind for kind, _ in self.out], ["assistant_message", "user_note", "assistant_message"])
        self.assertEqual(self.out[2][1]["blocks"][0]["text"], "Main answer")
        self.t.feed(notified())
        self.t.feed(result(usage(1, 0, 42000, 10)))
        self.assertEqual(len(self.out), 4)                       # the end note; the result has nothing to attach to yet
        self.t.feed(say("Subagent says done", usage(1, 0, 23000, 5)))
        self.t.feed(result(usage(1, 0, 23000, 7)))
        last = self.out[-1][1]
        self.assertEqual(last["usage"]["prompt_tokens"], 23001)
        self.assertEqual(last["usage"]["completion_tokens"], 7 + 10)
        self.assertEqual(last["usage"]["total_tokens"], 23008 + 42011)

    def test_background_bash_is_not_a_subagent(self):
        self.t.feed(started(task="b1", task_type="local_bash"))
        self.t.feed(notified(task="b1"))
        self.assertEqual(self.out, [])

    def test_unfinished_subagent_reported_on_flush(self):
        self.t.feed(started())
        self.t.feed(notified(task="other"))
        self.t.flush()
        self.assertEqual(len(self.out), 2)
        self.assertIn("cut off without reporting an end", self.out[1][1]["text"])

    def test_killed_status(self):
        self.t.feed(started())
        self.t.feed(notified(status="killed", tools=0, ms=600000))
        self.assertIn("(stopped, 10 min)", self.out[1][1]["text"])


class TranscriptPath(unittest.TestCase):
    def test_path_rule(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cwd = Path("/home/u/work/my-project")
            f = Path(d) / "projects" / "-home-u-work-my-project" / "s1" / "subagents" / "agent-a1.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text("")
            self.assertEqual(RUN.subagent_transcript({"config_dir": d}, cwd, "s1", "a1"), str(f))
            self.assertEqual(RUN.subagent_transcript({"config_dir": d}, cwd, "s1", "a2"), "")
            self.assertEqual(RUN.subagent_transcript({"config_dir": d}, cwd, "s1", "../x"), "")
