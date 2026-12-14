#!/usr/bin/env python3
"""test_auto_read.py: read messages auto-archived: after a turn ends normally, ③ moves the "read" ones in inbox
into `inbox/read/` by evidence in the log; bodies are matched only in this turn's tool results, calls are not parsed.

Needs Python 3.11+.
"""
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def _repo_root(start: Path) -> Path:
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
spec = importlib.util.spec_from_file_location("driver_under_test_ar", REPO / "instance" / "runtime" / "run.py")
STEP = importlib.util.module_from_spec(spec)
spec.loader.exec_module(STEP)


BODY = "Please recheck Thursday's offline summary; the three report totals must match the last raw input."
LINE1 = "Hash changes go only in the separate check table; never overwrite the raw values there."
LINE2 = "Rerun the offline summary in another temp dir and check the three listed records keep order."
TAIL = "Finally, file what still needs a manual check after dedup."
LONG = "\n".join((BODY, LINE1, LINE2, TAIL))
PART = "\n".join((LINE1, LINE2))
SECOND = 10**9


def wake(seq=1):
    return {"seq": seq, "type": "user_message", "payload": {"text": "New messages in inbox.", "files": []}}


def result(text, seq=2, **fields):
    return {"seq": seq, "type": "tool_result", "payload": {"tool_use_id": "t1", "name": "bash",
            "inline": text, "is_error": False, **fields}}


def mcp(*texts, **fields):
    return result(json.dumps({"content": [{"type": "text", "text": t} for t in texts],
                              "structured_content": None}), **{"name": "mcp:lean.bash", **fields})


class ArchiveRead(unittest.TestCase):
    def setUp(self):
        self.inst = Path(tempfile.mkdtemp(prefix="auto-read-"))
        self.addCleanup(shutil.rmtree, self.inst, True)
        (self.inst / "inbox" / "read").mkdir(parents=True)

    def msg(self, name="a.md", body=BODY, head="to: a\nfrom: boss\nbudget: 3\n\n"):
        path = self.inst / "inbox" / name
        path.write_text(head + body + "\n", encoding="utf-8")
        return path

    def events(self, *events, prefix=True):
        ts = max((p.stat().st_ctime_ns // SECOND for p in self.inst.joinpath("inbox").iterdir()
                  if p.is_file()), default=1) + 1
        return [{"ts": ts, **event} for event in ((wake(),) if prefix else ()) + events]

    def archive(self, *events, prefix=True):
        return STEP.archive_read(self.inst, self.events(*events, prefix=prefix))

    def test_full_text_does_not_need_call_or_path(self):
        p = self.msg()
        self.msg("b.md", TAIL)
        self.assertEqual(self.archive(result("total 2\na.md\nb.md\n" + p.read_text())), ["a.md"])
        self.assertTrue((self.inst / "inbox" / "b.md").is_file())
        self.assertTrue((self.inst / "inbox" / "read" / "a.md").is_file())

    def test_unique_full_body(self):
        self.msg()
        self.assertEqual(self.archive(result(BODY)), ["a.md"])

    def test_whole_line_boundaries(self):
        self.msg()
        self.assertEqual(self.archive(result("prefix: " + BODY + " (suffix)")), [])

    def test_only_filenames_or_headers(self):
        p = self.msg()
        self.assertEqual(self.archive(result("a.md\n" + p.read_text().split("\n\n")[0])), [])

    def test_header_only_message(self):
        # a message without body counts by full message; so does one whose body lines look like headers with no blank line between
        p = self.msg(body="")
        self.assertEqual(self.archive(result("a.md\nto: a\n")), [])
        self.assertEqual(self.archive(result(p.read_text())), ["a.md"])
        q = self.msg("b.md", body="", head="to: a\ntype: note\nfrom: boss\nTODO: fix login\n")
        self.assertEqual(self.archive(result(q.read_text())), ["b.md"])

    def test_empty_file_is_archived(self):
        (self.inst / "inbox" / "a.md").write_text("\n  \n", encoding="utf-8")
        self.msg("b.md")
        self.assertEqual(self.archive(result("unrelated output")), ["a.md"])

    def test_long_line_truncated_by_read_tool(self):
        p = self.msg(body="L" * 3000)
        shown = "".join(f"{i:6}\t{line[:2000]}\n" for i, line in enumerate(p.read_text().splitlines(), 1))
        self.assertEqual(self.archive(result(shown, name="Read")), ["a.md"])

    def test_no_matching_from_model_or_call(self):
        p = self.msg()
        blocks = [{"kind": "text", "text": p.read_text()},
                  {"kind": "tool_use", "input": {"command": p.read_text(), "path": str(p)}}]
        self.assertEqual(self.archive({"seq": 2, "type": "assistant_message", "payload": {"blocks": blocks}}), [])

    def test_unique_long_fragment(self):
        self.msg(body=LONG)
        self.assertEqual(self.archive(result(PART)), ["a.md"])

    def test_unique_long_single_line_fragment(self):
        giant = LINE1 + LINE2 + BODY
        self.msg(body=LONG + "\n" + giant)
        self.assertEqual(self.archive(result(giant)), ["a.md"])

    def test_fragment_shared_by_two_messages(self):
        self.msg(body=LONG)
        self.msg("b.md", "\n".join((TAIL, LINE1, LINE2, BODY)))
        self.assertEqual(self.archive(result(PART)), [])

    def test_shared_prefix_disambiguated_by_another_line(self):
        self.msg(body=LONG)
        self.msg("b.md", "\n".join((TAIL, LINE1, LINE2, BODY)))
        self.assertEqual(self.archive(result(PART + "\n" + TAIL)), ["a.md"])

    def test_partial_line_or_noncontiguous_fragments(self):
        self.msg(body=LONG)
        for text in (LINE1 + "\n" + LINE2[:35], LINE1 + "\n[truncated]\n" + LINE2, LINE1):
            with self.subTest(text=text):
                self.assertEqual(self.archive(result(text)), [])

    def test_never_join_separate_tool_returns_or_mcp_text_blocks(self):
        self.msg(body=LONG)
        self.assertEqual(self.archive(result(LINE1), result(LINE2, 3), mcp(LINE1, LINE2)), [])

    def test_short_body_needs_its_envelope(self):
        p = self.msg(body="Sure")
        self.assertEqual(self.archive(result("build finished\nSure\nexit")), [])
        self.assertEqual(self.archive(result(p.read_text())), ["a.md"])

    def test_duplicate_body_is_one_read(self):
        # several messages with the same body count as one content, archived together once read, so they do not block each other into repeated wakes
        self.msg()
        self.msg("b.md", head="to: a\nfrom: other\nbudget: 3\n\n")
        self.assertEqual(self.archive(result(BODY)), ["a.md", "b.md"])

    def test_identical_files_are_archived_together(self):
        p = self.msg(body="Continue")
        self.msg("b.md", body="Continue")
        self.msg("c.md", body="Other")
        self.assertEqual(self.archive(result(p.read_text())), ["a.md", "b.md"])

    def test_body_embedded_in_another_candidate_is_ambiguous(self):
        # Ambiguous only if the message containing it also appears whole in the output
        self.msg()
        self.msg("b.md", TAIL + "\n" + BODY)
        self.assertEqual(self.archive(result(TAIL + "\n" + BODY)), ["b.md"])
        self.msg("b.md", TAIL + "\n" + BODY)
        self.assertEqual(self.archive(result(BODY)), ["a.md"])

    def test_same_result_can_identify_multiple_files(self):
        self.msg()
        self.msg("b.md", LINE1)
        self.assertEqual(self.archive(result(BODY + "\n" + LINE1)), ["a.md", "b.md"])

    def test_mcp_text_with_line_numbers_and_quotes(self):
        p = self.msg(body='short "quoted" body')
        numbered = "\r\n".join(f"{i}\t{line}" for i, line in enumerate(p.read_text().splitlines(), 1))
        self.assertEqual(self.archive(mcp(numbered)), ["a.md"])

    def test_partial_shell_success_vs_failed_read(self):
        p = self.msg(body="hello")
        tool = result(p.read_text() + "cat: read: Is a directory", is_error=True, exit=1)
        self.assertEqual(self.archive(tool), ["a.md"])

    def test_lean_bash_nonzero_still_returns_the_message(self):
        p = self.msg(body="hello")
        tool = mcp("exit=128\n" + p.read_text() + "fatal: not a git repository\n", is_error=True)
        self.assertEqual(self.archive(tool), ["a.md"])

    def test_claude_bash_nonzero_still_returns_the_message(self):
        p = self.msg(body="hello")
        tool = result("Exit code 2\n" + p.read_text() + "ls: DECISION.md: No such file\n",
                      name="Bash", is_error=True)
        self.assertEqual(self.archive(tool), ["a.md"])

    def test_error_results_count_by_content_in_any_adapter(self):
        # erroring results also count by content; no more whitelist by the adapter's exit-code format
        text = self.msg().read_text()
        for tool in (
            result("Exit code 2\n" + text, name="Read", is_error=True),
            result(text + "\nCommand exited with code 1", name="bash", is_error=True),
            mcp("exit=128\nfile not found\n", text, is_error=True),
            result("exit=128\n" + text, name="mcp:lean.bash", is_error=True),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(self.archive(tool), ["a.md"])
                (self.inst / "inbox" / "read" / "a.md").replace(self.inst / "inbox" / "a.md")

    def test_error_results_without_message_content(self):
        text = self.msg().read_text()
        for tool in (
            result(json.dumps({"message": "exit=128\n" + text}), name="mcp:lean.bash", is_error=True),
            result("Exit code 2\n" + text.split("\n\n", 1)[0], name="Bash", is_error=True),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(self.archive(tool), [])

    def test_result_before_current_file_version(self):
        p = self.msg()
        event = result(p.read_text())
        event["ts"] = p.stat().st_ctime_ns // SECOND - 1
        self.assertEqual(self.archive(event), [])

    def test_same_second_only_accepts_complete_current_envelope(self):
        p = self.msg()
        sec = p.stat().st_ctime_ns // SECOND
        for old in (BODY, p.read_text().replace("budget: 3", "budget: 2")):
            self.assertEqual(self.archive({**result(old), "ts": sec}), [])
        self.assertEqual(self.archive({**result(p.read_text()), "ts": sec}), ["a.md"])

    def test_version_rechecked_at_move(self):
        p = self.msg()
        real = STEP.read_versions

        def change_after_match(*args):
            found = real(*args)
            self.assertIn("a.md", found)
            replacement = p.with_suffix(".tmp")
            replacement.write_text(p.read_text(), encoding="utf-8")
            replacement.replace(p)
            return found

        with patch.object(STEP, "read_versions", side_effect=change_after_match):
            self.assertEqual(self.archive(result(p.read_text())), [])

    def test_error_requires_current_full_file_and_keeps_old_archive(self):
        head = "from: @system\n\n"
        p = self.msg("ERROR.md", LONG + "\nnew error", head=head)
        old = self.inst / "inbox" / "read" / "ERROR.md"
        old.write_text(head + LONG + "\n", encoding="utf-8")
        self.assertEqual(self.archive(result(old.read_text()), result(LONG + "\nnew error", 3)), [])
        self.assertEqual(self.archive(result(p.read_text())), ["ERROR.md"])
        self.assertEqual(old.read_text(), head + LONG + "\n")
        self.assertTrue(old.with_name("ERROR-2.md").is_file())

    def test_budget_zero_and_stopped_are_archived_when_read(self):
        # stopped messages are archived once read too (no longer left in inbox forever); whether to still do them is for the model to ask
        note = self.msg("notice.md", "FYI", head="from: boss\nbudget: 0\n\n")
        stopped = self.msg("stopped.md", head="from: boss\nbudget: 0\nstopped: now\n\n")
        self.assertEqual(self.archive(result(stopped.read_text() + note.read_text())),
                         ["notice.md", "stopped.md"])

    def test_old_round_no_wake_and_already_moved(self):
        p = self.msg()
        text = p.read_text()
        self.assertEqual(self.archive(result(text, 0)), [])
        self.assertEqual(self.archive(result(text), prefix=False), [])
        p.replace(p.parent / "read" / p.name)
        self.assertEqual(self.archive(result(text)), [])

    def test_oversized_inputs_use_their_beginning(self):
        # oversized messages / overlong results are no longer given up entirely; only their beginning is compared
        p = self.msg(body=LONG)
        head_len = len(p.read_text().encode()) - len(TAIL.encode()) - 1
        with patch("inbox_read_evidence.READ_MAX", head_len):
            self.assertEqual(self.archive(result(PART)), ["a.md"])
        p.parent.joinpath("read", "a.md").replace(p)
        with patch("inbox_read_evidence.OUTPUT_MAX", len(p.read_text()) - len(TAIL) - 1):
            self.assertEqual(self.archive(result(p.read_text())), ["a.md"])
        p.parent.joinpath("read", "a.md").replace(p)
        with patch("inbox_read_evidence.OUTPUT_MAX", 10):
            self.assertEqual(self.archive(result(p.read_text())), [])

    def _job_receipt(self, jid="0123456789abcdef0123456789abcdef", legacy=False):
        log = self.inst / "jobs" / f"{jid}.log"
        body = (f"后台任务 已完成：跑回归\n任务号：{jid}\n退出码：0\n日志：{log}" if legacy   # legacy Chinese job receipt from before the English localization
                else f"Background job done: run regression\nJob: {jid}\nExit code: 0\nLog: {log}")
        return self.msg(f"job-{jid}.md", body=body,
                        head="to: a\nfrom: @jobs\nbudget: 1\ntype: note\n\n"), jid, log

    def test_job_receipt_archived_when_log_read_after_completion(self):
        # after the job ended (ts > receipt second), the matching log was read successfully: the receipt is auto-archived to avoid another wake
        p, jid, log = self._job_receipt()
        sec = max(p.stat().st_mtime_ns, p.stat().st_ctime_ns) // SECOND
        call_ev = {"seq": 2, "ts": sec + 1, "type": "assistant_message",
                   "payload": {"blocks": [{"kind": "tool_use", "id": "c1", "name": "read_file",
                                           "input": {"Path": str(log)}}]}}
        res_ev = {"seq": 3, "ts": sec + 1, "type": "tool_result",
                  "payload": {"tool_use_id": "c1", "name": "read_file", "inline": "12 lines, 300 bytes", "is_error": False}}
        self.assertEqual(STEP.archive_read(self.inst, [{"ts": sec - 5, **wake()}, call_ev, res_ev]), [p.name])
        self.assertTrue((self.inst / "inbox" / "read" / p.name).is_file())

    def test_job_receipt_written_before_d198_still_recognized(self):
        p, jid, log = self._job_receipt(legacy=True)
        sec = max(p.stat().st_mtime_ns, p.stat().st_ctime_ns) // SECOND
        call_ev = {"seq": 2, "ts": sec + 1, "type": "assistant_message",
                   "payload": {"blocks": [{"kind": "tool_use", "id": "c1", "name": "bash",
                                           "input": {"command": f"cat {log}"}}]}}
        res_ev = {"seq": 3, "ts": sec + 1, "type": "tool_result",
                  "payload": {"tool_use_id": "c1", "name": "bash", "inline": "ok", "is_error": False}}
        self.assertEqual(STEP.archive_read(self.inst, [{"ts": sec - 5, **wake()}, call_ev, res_ev]), [p.name])

    def test_job_receipt_not_archived_when_log_peeked_before_completion_or_errored(self):
        # Peeking at the log while the job still runs (ts <= sec) or a failing log read must not archive, so the completion notice is never swallowed
        p, jid, log = self._job_receipt()
        sec = max(p.stat().st_mtime_ns, p.stat().st_ctime_ns) // SECOND
        peek_call = {"seq": 2, "ts": sec - 1, "type": "assistant_message",
                     "payload": {"blocks": [{"kind": "tool_use", "id": "c1", "name": "bash",
                                             "input": {"command": f"tail -n 20 {log}"}}]}}
        peek_res = {"seq": 3, "ts": sec, "type": "tool_result",
                    "payload": {"tool_use_id": "c1", "name": "bash", "inline": "running...", "is_error": False}}
        err_call = {"seq": 4, "ts": sec + 2, "type": "assistant_message",
                    "payload": {"blocks": [{"kind": "tool_use", "id": "c2", "name": "bash",
                                            "input": {"command": f"cat {log}"}}]}}
        err_res = {"seq": 5, "ts": sec + 2, "type": "tool_result",
                   "payload": {"tool_use_id": "c2", "name": "bash", "inline": "No such file", "is_error": True}}
        self.assertEqual(STEP.archive_read(self.inst, [{"ts": sec - 5, **wake()}, peek_call, peek_res, err_call, err_res]), [])
        self.assertTrue(p.is_file())

    def test_job_receipt_archived_when_status_or_list_all_shows_terminal(self):
        # `ops.py jobs status <id>` or `ops.py jobs list --all` (text lines / --json) showing a final state → archived; running does not count
        p, jid, _ = self._job_receipt()
        sec = max(p.stat().st_mtime_ns, p.stat().st_ctime_ns) // SECOND
        running_json = json.dumps({"id": jid, "state": "running", "description": "run regression"})
        running_line = f"{jid}  running  just now  run regression"
        events = [{"ts": sec - 5, **wake()},
                  {"ts": sec, **result(running_json, seq=2)},
                  {"ts": sec + 1, **result(running_line, seq=3)}]
        self.assertEqual(STEP.archive_read(self.inst, events), [])
        self.assertTrue(p.is_file())

        # single final-state JSON from status
        done_json = json.dumps({"id": jid, "state": "done", "exit_code": 0, "description": "run regression"}, indent=2)
        self.assertEqual(STEP.archive_read(self.inst, events + [{"ts": sec, **result(done_json, seq=4)}]), [p.name])
        self.assertTrue((self.inst / "inbox" / "read" / p.name).is_file())

        # compact text lines of list --all (with failed(1) / done etc.)
        p2, jid2, _ = self._job_receipt("fedcba9876543210fedcba9876543210")
        sec2 = max(p2.stat().st_mtime_ns, p2.stat().st_ctime_ns) // SECOND
        list_text = f"otherid  running  just now  other\n{jid2}  failed(1)  [11-26 16:29]  run regression\n"
        self.assertEqual(STEP.archive_read(self.inst, [{"ts": sec2 - 5, **wake()}, {"ts": sec2, **result(list_text, seq=2)}]), [p2.name])
        self.assertTrue((self.inst / "inbox" / "read" / p2.name).is_file())

        # array from list --all --json
        p3, jid3, _ = self._job_receipt("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        sec3 = max(p3.stat().st_mtime_ns, p3.stat().st_ctime_ns) // SECOND
        list_json = json.dumps([{"id": "other", "state": "running"}, {"id": jid3, "state": "done"}])
        self.assertEqual(STEP.archive_read(self.inst, [{"ts": sec3 - 5, **wake()}, {"ts": sec3, **result(list_json, seq=2)}]), [p3.name])
        self.assertTrue((self.inst / "inbox" / "read" / p3.name).is_file())


if __name__ == "__main__":
    unittest.main()
