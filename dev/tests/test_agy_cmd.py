#!/usr/bin/env python3
"""test_agy_cmd.py: how the agy adapter starts `agy -p`, translates events and classifies errors. Needs 3.11+."""
import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path


def _repo_root(start: Path) -> Path:
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
spec = importlib.util.spec_from_file_location("agy_run_under_test", REPO / "adapters" / "agy" / "run.py")
AG = importlib.util.module_from_spec(spec)
spec.loader.exec_module(AG)


class TurnCmd(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AAIO_TEST_AGY_CMD", None)

    def test_fresh_defaults(self):
        cmd = AG.turn_cmd({}, "", "hello")
        self.assertEqual(cmd[0], "agy")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("--conversation", cmd)
        self.assertEqual(cmd[-2:], ["-p", "hello"])

    def test_resume_and_block_keys(self):
        cmd = AG.turn_cmd({"model": "gemini-3.8-flash-low", "effort": "high", "mode": "plan", "sandbox": True,
                           "permissions": "ask", "command": "/opt/agy --x", "extra_args": ["--a"]}, "c-1", "p")
        self.assertEqual(cmd[:2], ["/opt/agy", "--x"])
        self.assertEqual(cmd[cmd.index("--conversation") + 1], "c-1")
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-3.8-flash-low")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertIn("--sandbox", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[-3:], ["--a", "-p", "p"])

    def test_spike_override(self):
        os.environ["AAIO_TEST_AGY_CMD"] = "python3 fake.py"
        try:
            self.assertEqual(AG.turn_cmd({"command": "x"}, "", "p")[:2], ["python3", "fake.py"])
        finally:
            os.environ.pop("AAIO_TEST_AGY_CMD")


class Translate(unittest.TestCase):
    def feed(self, evs, **kw):
        t = AG.Translator("p", **kw)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for ev in evs:
                t.feed(ev)
            t.flush()
        import json
        return t, [json.loads(l)["event"] for l in out.getvalue().splitlines()]

    @staticmethod
    def step(i, stype, state, **extra):
        return {"event": "step_update", "step_update": {"step_index": i, "state": state, "step_type": stype, **extra}}

    def test_usage_is_input_plus_cache(self):
        self.assertEqual(AG.usage_of({"input_tokens": 10, "cache_read_tokens": 90, "output_tokens": 5}),
                         {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105})
        self.assertIsNone(AG.usage_of({}))

    def test_text_deltas_joined_tool_error(self):
        t, evs = self.feed([
            {"event": "init", "conversation_id": "c9"},
            self.step(1, "tool", "ACTIVE", tool_name="read_file", tool_info={"parameters": {"Path": "/x"}}),
            self.step(1, "tool", "ERROR", tool_name="read_file",
                      tool_info={"parameters": {"Path": "/x"}, "error": {"type": "TOOL_ERROR", "message": "nope"}}),
            self.step(2, "agent_response", "ACTIVE", text_delta="a"),
            self.step(2, "agent_response", "DONE", text_delta="b\n"),
            {"event": "result", "result": {"status": "SUCCESS"}},
        ])
        self.assertEqual(t.conv, "c9")
        self.assertEqual([e["type"] for e in evs], ["assistant_message", "tool_result", "assistant_message"])
        self.assertTrue(evs[1]["payload"]["is_error"])
        self.assertEqual(evs[1]["payload"]["inline"], "nope")
        self.assertEqual(evs[2]["payload"]["blocks"][0]["text"], "ab")
        self.assertEqual(t.outcome(0, ""), (True, None))

    def test_unfinished_text_still_lands(self):
        t, evs = self.feed([self.step(3, "agent_response", "ACTIVE", text_delta="half a sentence")])
        self.assertEqual(evs[0]["payload"]["blocks"][0]["text"], "half a sentence")
        ok, err = t.outcome(-9, "")
        self.assertFalse(ok)
        self.assertEqual(err["class"], "transient")

    def test_inbox_read_gets_body_only_for_whole_inbox_reads(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".aaio" / "inbox").mkdir(parents=True)
            (root / ".aaio" / "inbox" / "m.md").write_text("to: a\n\nbody text\n", encoding="utf-8")
            (root / "other.md").write_text("something else\n", encoding="utf-8")
            reads = [({"Path": ".aaio/inbox/m.md"}, True),
                     ({"Path": str(root / ".aaio" / "inbox" / "m.md")}, True),
                     ({"Path": ".aaio/inbox/m.md", "StartLine": 2}, False),
                     ({"Path": "other.md"}, False),
                     ({"Path": ".aaio/inbox/../../other.md"}, False)]
            for params, want in reads:
                _, evs = self.feed([self.step(1, "tool", "DONE", tool_name="read_file",
                                              tool_info={"parameters": params, "output": "3 lines"})],
                                   inbox=root / ".aaio" / "inbox", cwd=root)
                inline = evs[1]["payload"]["inline"]
                self.assertEqual("body text" in inline or "something else" in inline, want, (params, inline))

    def test_command_exit_and_crlf(self):
        _, evs = self.feed([self.step(1, "tool", "DONE", tool_name="run_command", tool_info={
            "parameters": {"CommandLine": "false"}, "output": "Command exited with code 1.\n\nCommand output:\nx\r\n"})])
        res = evs[1]["payload"]
        self.assertEqual(res["exit"], 1)
        self.assertTrue(res["is_error"])
        self.assertNotIn("\r", res["inline"])


    def test_usage_without_text_rides_on_the_next_call(self):
        """replies that only start tools also report usage: attached to the immediately following call, not dropped."""
        _, evs = self.feed([
            self.step(1, "agent_response", "DONE", usage={"input_tokens": 5, "output_tokens": 1}),
            self.step(2, "tool", "ACTIVE", tool_name="run_command", tool_info={"parameters": {"CommandLine": "ls"}}),
            self.step(3, "tool", "ACTIVE", tool_name="run_command", tool_info={"parameters": {"CommandLine": "pwd"}}),
            self.step(4, "agent_response", "DONE", text_delta="ok", usage={"input_tokens": 9, "output_tokens": 2})])
        self.assertEqual(evs[0]["payload"]["usage"], {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6})
        self.assertNotIn("usage", evs[1]["payload"])
        self.assertEqual(evs[2]["payload"]["usage"]["total_tokens"], 11)

    def test_subagent_step_emits_tool_pair_and_carries_usage(self):
        """agy emits step_type='subagent' with subagent_info; translate into tool_use + tool_result and preserve carry usage."""
        sub_active = {"type_name": "research", "role": "Observer Researcher", "initial_prompt": "Inspect observer"}
        sub_done = {**sub_active, "conversation_id": "sub-123", "log_uri": "file:///tmp/sub-123/transcript.jsonl"}
        _, evs = self.feed([
            self.step(1, "agent_response", "DONE", usage={"input_tokens": 20, "cache_read_tokens": 80, "output_tokens": 4}),
            self.step(2, "subagent", "ACTIVE", tool_name="invoke_subagent", subagent_info=sub_active),
            self.step(2, "subagent", "DONE", tool_name="invoke_subagent", duration_seconds=12.4, subagent_info=sub_done),
        ])
        self.assertEqual([e["type"] for e in evs], ["assistant_message", "tool_result"])
        call = evs[0]["payload"]
        self.assertEqual(call["usage"], {"prompt_tokens": 100, "completion_tokens": 4, "total_tokens": 104})
        blk = call["blocks"][0]
        self.assertEqual(blk["kind"], "tool_use")
        self.assertEqual(blk["name"], "invoke_subagent")
        self.assertEqual(blk["input"]["description"], "Observer Researcher (research)")
        self.assertEqual(blk["input"]["prompt"], "Inspect observer")
        res = evs[1]["payload"]
        self.assertEqual(res["tool_use_id"], blk["id"])
        self.assertEqual(res["name"], "invoke_subagent")
        self.assertFalse(res["is_error"])
        self.assertIn("Observer Researcher (research) · started · 12s", res["inline"])
        self.assertIn("conversation_id: sub-123", res["inline"])
        self.assertIn("log: /tmp/sub-123/transcript.jsonl", res["inline"])

    def test_subagent_error_without_tool_name_defaults_to_subagent(self):
        _, evs = self.feed([
            self.step(5, "subagent", "ERROR", subagent_info={"role": "Worker"},
                      tool_info={"error": {"message": "spawn denied"}}),
        ])
        self.assertEqual([e["type"] for e in evs], ["assistant_message", "tool_result"])
        self.assertEqual(evs[0]["payload"]["blocks"][0]["name"], "subagent")
        self.assertTrue(evs[1]["payload"]["is_error"])
        self.assertEqual(evs[1]["payload"]["inline"], "spawn denied")


class WakeBlobRef(unittest.TestCase):
    """Overflowed >1MB wake user_message rows stored in event_blobs must still decode in all 4 adapters and ops.py."""

    def test_all_adapters_and_ops_decode_blob_ref_wake(self):
        import gzip, json, sqlite3
        with tempfile.TemporaryDirectory() as d:
            inst = Path(d)
            (inst / "local").mkdir()
            (inst / "local" / "session").write_text("sid1\n", encoding="utf-8")
            db = inst / "local" / "events.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                "CREATE TABLE events (session_id TEXT, seq INTEGER, ts REAL, type TEXT, payload BLOB);"
                "CREATE TABLE event_blobs (session_id TEXT, seq INTEGER, blob BLOB);"
            )
            full = {"text": "giant wake body", "files": ["big.md"], "attempt": 0}
            stub = {"_blob_ref": True, "bytes": 2_000_000}
            conn.execute("INSERT INTO events VALUES (?,?,?,?,?)",
                         ("sid1", 1, 1.0, "user_message", gzip.compress(json.dumps(stub).encode())))
            conn.execute("INSERT INTO event_blobs VALUES (?,?,?)",
                         ("sid1", 1, gzip.compress(json.dumps(full).encode())))
            conn.commit()
            conn.close()

            for rel in ("adapters/agy/run.py", "adapters/claude/run.py", "adapters/codex/run.py", "adapters/pi/run.py"):
                sp = importlib.util.spec_from_file_location(f"mod_{rel.replace('/', '_')}", REPO / rel)
                mod = importlib.util.module_from_spec(sp)
                sp.loader.exec_module(mod)
                self.assertEqual(mod.wake_text(io.StringIO(json.dumps({"prompt": "giant wake body"}))),
                                 "giant wake body", rel)
                self.assertEqual(mod.wake_text(io.StringIO("not json")), mod.DEFAULT_PROMPT, rel)
                self.assertEqual(mod.wake_text(io.StringIO("")), mod.DEFAULT_PROMPT, rel)

            sp = importlib.util.spec_from_file_location("ops_blob_under_test", REPO / "instance" / "runtime" / "ops.py")
            ops = importlib.util.module_from_spec(sp)
            sp.loader.exec_module(ops)
            self.assertEqual(ops.current_round(inst), ("sid1", 1, ["big.md"]))


class Quota(unittest.TestCase):
    GROUPS = [
        {"name": "Gemini Models", "description": "Models within this group: Gemini 3.8 Flash", "buckets": [
            {"window": "weekly", "remaining_fraction": 0.99, "reset_time": "2026-11-30T00:19:25Z"},
            {"window": "5h", "remaining_fraction": 0.05, "reset_time": "2026-11-23T05:19:25Z"}]},
        {"name": "Claude and GPT models",
         "description": "Models within this group: Claude Sonnet 4.6, Claude Opus 4.6, GPT-OSS 120B",
         "buckets": [{"window": "5h", "remaining_fraction": 1, "reset_time": "2026-11-23T06:30:52Z"}]}]

    def test_pick_group_by_id_or_display_name(self):
        for model, want in [("gemini-3.8-flash-medium", "Gemini Models"), ("Gemini 3.8 Flash (Medium)", "Gemini Models"),
                            ("claude-opus-4-6-thinking", "Claude and GPT models"),
                            ("gpt-oss-120b-medium", "Claude and GPT models"), ("nosuch", None), ("", None)]:
            got = AG.pick_group(self.GROUPS, model)
            self.assertEqual(got and got["name"], want, model)

    def test_record_for_known_model(self):
        rec = AG.quota_record({"groups": self.GROUPS}, "gemini-3.8-flash-low", 100.0)
        self.assertEqual(rec["status"], "allowed_warning")
        self.assertEqual(rec["group"], "Gemini Models")
        self.assertEqual([w["name"] for w in rec["windows"]], ["seven_day", "five_hour"])
        self.assertEqual(rec["windows"][1]["utilization"], 0.95)
        self.assertEqual(rec["resets_at"], AG._epoch("2026-11-23T05:19:25Z"))
        self.assertEqual(AG._epoch("1970-01-01T00:01:00Z"), 60)

    def test_record_for_unknown_model_lists_every_group(self):
        rec = AG.quota_record({"groups": self.GROUPS}, "", 1.0)
        self.assertIsNone(rec["group"])
        self.assertEqual(len(rec["windows"]), 3)
        self.assertTrue(rec["windows"][0]["name"].startswith("Gemini Models · "))
        self.assertIsNone(AG.quota_record({"groups": []}, "x", 1.0))

    def test_tie_at_zero_picks_later_reset_and_unknown_group_does_not_hold(self):
        both_zero = [{"name": "Gemini Models", "description": "Gemini 3.8 Flash", "buckets": [
            {"window": "5h", "remaining_fraction": 0.0, "reset_time": "2026-11-23T05:19:25Z"},
            {"window": "weekly", "remaining_fraction": 0.0, "reset_time": "2026-11-30T00:19:25Z"}]}]
        rec = AG.quota_record({"groups": both_zero}, "gemini-3.8-flash-high", 100.0)
        self.assertEqual(rec["status"], "rejected")
        self.assertEqual(rec["resets_at"], AG._epoch("2026-11-30T00:19:25Z"))
        # When the current model's group is unknown: write quota.json but not hold (so another group at 0% does not block wrongly)
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            inst = Path(d)
            (inst / "local").mkdir()
            orig = {"class": "transient", "message": "boom"}
            with mock.patch.object(AG, "fetch_usage", return_value={"groups": both_zero}), \
                 mock.patch.object(AG, "current_model", return_value="unknown-model"):
                err = AG.refresh_quota(inst, {}, False, orig)
            self.assertEqual(err, orig)
            self.assertTrue((inst / "local" / "quota.json").is_file())
            self.assertFalse((inst / "local" / "hold").exists())


class Errors(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(AG.classify('invalid model selection (--model "x")'), "permanent")
        self.assertEqual(AG.classify("connection reset"), "transient")

    def test_result_error(self):
        t = AG.Translator("p")
        t.feed({"event": "result", "result": {"status": "ERROR", "error": "model nosuch is not recognized as a known model"}})
        ok, err = t.outcome(1, "")
        self.assertFalse(ok)
        self.assertEqual(err["class"], "permanent")


if __name__ == "__main__":
    unittest.main()
