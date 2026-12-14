#!/usr/bin/env python3
"""test_observer_data.py: unit tests of the observer backend (standard-library unittest, the display side untouched).

Build a temp instance tree (hand-written `registry.toml` and instance dirs; events written into a real db with `Log`
from `runtime/run.py`), then assert the shape and content of each action (blocks / inbox snapshot / context use / sending);
for the HTTP layer, start a server on a temp port and hit it with `urllib`.

Needs Python 3.11+ (`tomllib`): `python3.11 -m unittest discover -s tests -v`,
or directly `python3.11 tests/test_observer_data.py`.
"""
import base64
import importlib.util
import contextlib
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import os
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
sys.path.insert(0, str(REPO / "observer"))

import observer_data  # noqa: E402
import observer_http  # noqa: E402


def load_step():
    spec = importlib.util.spec_from_file_location("driver_under_test", REPO / "instance" / "runtime" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STEP = load_step()
THINKING = "Let me see what this is about"


def blocks_text(event: dict) -> str:
    return "\n".join(b["text"] for b in event["blocks"])


def by_kind(event: dict, kind: str) -> list:
    return [b for b in event["blocks"] if b["kind"] == kind]



def _write_stub(path, body, encoding="utf-8"):
    """Write a directly executable recruit.py stub (the real recruit.py is an sh wrapper; the observer executes it directly)."""
    path.write_text(f"#!{sys.executable}\n" + body, encoding=encoding)
    path.chmod(0o755)


class Base(unittest.TestCase):
    """A small temp tree: managerA (top level) with workerA1 under it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="observer-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.worker = self._instance("workerA1")
        self.boss = self._instance("managerA", own_table=(
            '[[instance]]\nname = "workerA1"\npath = "%s"\n' % self.worker))
        (self.home / observer_data.REGISTRY).write_text(
            '[[instance]]\nname = "managerA"\npath = "%s"\n' % self.boss, encoding="utf-8")

    def _instance(self, name: str, own_table: str = "") -> Path:
        inst = self.root / name
        (inst / "local").mkdir(parents=True)
        (inst / "inbox").mkdir()
        (inst / "outbox").mkdir()
        (inst / "IDENTITY.md").write_text(f"You are {name}\n", encoding="utf-8")
        if own_table:
            (inst / observer_data.REGISTRY).write_text(own_table, encoding="utf-8")
        return inst

    def status(self, inst: Path, state: str, age: int = 3) -> None:
        (inst / observer_data.STATUS_NAME).write_text(
            json.dumps({"state": state, "ts": time.time() - age}), encoding="utf-8")

    def append(self, inst: Path, type_: str, payload: dict) -> None:
        STEP.Log(inst).append(type_, payload)

    def answer(self, inst: Path, text: str, tokens: int = 12, prompt: int = None) -> None:
        usage = {"total_tokens": tokens}
        if prompt is not None:
            usage["prompt_tokens"] = prompt
        self.append(inst, "assistant_message", {
            "blocks": [{"kind": "thinking", "provider": "deepseek", "model": "m",
                        "opaque_b64": base64.b64encode(THINKING.encode("utf-8")).decode("ascii")},
                       {"kind": "text", "text": text}],
            "usage": usage})

    def _fake_watch(self) -> None:
        """Stand in for watch: start a process (`watch.py` on its cmdline) that, on `SIGUSR1`,
        writes into `<global dir>/poked`, proving "ask it to scan at once" really arrived."""
        src = ("import pathlib, signal, sys, time\n"
               "def h(s, f):\n"
               "    pathlib.Path(sys.argv[2], 'poked').write_text('ok', encoding='utf-8')\n"
               "signal.signal(signal.SIGUSR1, h)\n"
               "pathlib.Path(sys.argv[2], 'watch-ready').write_text('x')\n"
               "time.sleep(30)\n")
        proc = subprocess.Popen([sys.executable, "-c", src, "watch.py", str(self.home)])
        self.addCleanup(proc.kill)
        (self.home / observer_data.WATCH_PID).write_text(f"{proc.pid}\n", encoding="utf-8")
        self._wait(self.home / "watch-ready", 30)   # wait until its signal handler is installed, by its own report (a fixed 0.2 s sleep is not enough on a busy machine,
                                                    # and an early signal would simply kill it)

    def _wait(self, path: Path, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if path.exists():
                return True
            time.sleep(0.05)
        return False


class DataTest(Base):
    def test_tree_shape_and_state(self):
        self.status(self.boss, "running", age=7)
        (self.boss / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
        self.append(self.boss, "user_message", {"text": "wake", "files": ["0001.md"], "attempt": 0})
        self.answer(self.boss, "done", tokens=20)
        (self.boss / observer_data.CONFIG_POINTER).parent.mkdir(parents=True, exist_ok=True)
        (self.boss / observer_data.CONFIG_POINTER).write_text("config1\n", encoding="utf-8")

        tree = observer_data.Backend(self.home).tree()
        self.assertEqual(tree["home"], str(self.home))
        self.assertEqual([row["name"] for row in tree["instances"]], ["managerA", "workerA1"],
                         "the tree should come in level order")
        boss, worker = tree["instances"]
        self.assertEqual((boss["depth"], boss["has_children"]), (0, True))
        self.assertEqual((worker["depth"], worker["has_children"]), (1, False))
        self.assertEqual(boss["state"], "running")
        self.assertEqual(boss["state_age"], 7)
        self.assertEqual(boss["inbox"], 1)
        self.assertEqual(boss["events"], 2)
        self.assertEqual(boss["tokens"], 20)
        self.assertEqual(boss["provider"], "config1", "the config button always shows the config block, not the provider the adapter reports in thinking blocks")
        self.assertEqual(worker["state"], "unknown")

    def test_stalled_wins_over_status_file(self):
        self.status(self.boss, "idle")
        (self.boss / observer_data.STALLED_NAME).write_text("# stalled\n", encoding="utf-8")
        row = observer_data.Backend(self.home).tree()["instances"][0]
        self.assertEqual(row["state"], "stalled")
        self.assertTrue(row["stalled"])

    def test_events_and_cursor(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": []})
        self.answer(self.boss, "first")
        self.append(self.boss, "tool_result", {"tool_use_id": "c1", "inline": "ok",
                                               "is_error": False, "name": "bash", "exit": 0})
        backend = observer_data.Backend(self.home)

        everything = backend.events("managerA")
        self.assertEqual(everything["instance"], "managerA")
        self.assertEqual(everything["session_status"], "active")
        self.assertEqual(everything["last_seq"], 3)
        self.assertEqual([e["type"] for e in everything["events"]],
                         ["user_message", "assistant_message", "tool_result"])
        self.assertTrue(all(e["blocks"][0]["text"].startswith(f"[{e['seq']}]")
                            for e in everything["events"]),
                        "each event's first block should carry seq and time")
        self.assertTrue(all(isinstance(b["text"], str) and isinstance(b["folded"], str)
                            and isinstance(b["fold"], bool)
                            for e in everything["events"] for b in e["blocks"]),
                        "every block should have text / folded / fold")
        self.assertIn("(thinking · deepseek)", blocks_text(everything["events"][1]))

        tail = backend.events("managerA", after=2)
        self.assertEqual([e["seq"] for e in tail["events"]], [3], "the cursor should give only new ones")

    def test_preview_only_while_uncovered(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": []})
        (self.boss / observer_data.PREVIEW_NAME).write_text(
            json.dumps({"type": "thinking_delta", "text": "hmm"}) + "\n"
            + json.dumps({"type": "text_delta", "text": "writing"}) + "\n", encoding="utf-8")
        backend = observer_data.Backend(self.home)

        preview = backend.preview("managerA")
        self.assertEqual(preview["kind"], "stream")
        self.assertEqual([b["kind"] for b in preview["blocks"]], ["thinking", "text"])
        self.assertIn("(thinking) hmm", preview["blocks"][0]["text"])
        self.assertIn("writing", preview["blocks"][1]["text"])

        self.answer(self.boss, "written")                 # the log covers this part
        after = backend.preview("managerA")
        self.assertIsNone(after["kind"])
        self.assertEqual(after["blocks"], [])

    def test_no_stream_preview_after_assistant_event(self):
        """No held-reply preview: after an assistant event response.part is stale and not shown."""
        self.answer(self.boss, "earlier block")
        (self.boss / observer_data.PREVIEW_NAME).write_text(
            json.dumps({"type": "text_delta", "text": "new answer", "pending_reply": True}))
        preview = observer_data.Backend(self.home).preview("managerA")
        self.assertIsNone(preview["kind"])
        self.assertEqual(preview["blocks"], [])

    def test_tool_preview_from_running_dir(self):
        self.append(self.boss, "assistant_message", {"blocks": [
            {"kind": "tool_use", "id": "c9", "name": "bash", "input": {"command": "ls"}}]})
        (self.boss / observer_data.RUNNING_DIR).mkdir()
        (self.boss / observer_data.RUNNING_DIR / "c9.out").write_text("half the output\n", encoding="utf-8")
        preview = observer_data.Backend(self.home).preview("managerA")
        self.assertEqual(preview["kind"], "tool")
        self.assertIn("half the output", "\n".join(b["text"] for b in preview["blocks"]))

    def test_send_writes_inbox(self):
        backend = observer_data.Backend(self.home)
        answer = backend.send("workerA1", "get to work")
        self.assertTrue(answer["ok"])
        path = Path(answer["path"])
        self.assertTrue(path.is_file())
        body = path.read_text(encoding="utf-8")
        self.assertTrue(body.startswith("to: workerA1\n"), body)
        self.assertIn("from: @user", body)
        self.assertIn("budget: 6", body)
        self.assertIn("get to work", body)
        self.assertEqual(answer["message"]["name"], path.name)
        self.assertEqual(answer["message"]["text"], "get to work")
        self.assertEqual(answer["message"]["state"], "unread")
        self.assertEqual(answer["message"]["from"], "You", "the model gets @user, people see \"You\"")
        self.assertIn(path.name, observer_data.draft_for(self.home, "workerA1"),
                      "a sent message should leave a draft")
        self.assertNotIn(path.name, observer_data.draft_for(self.home, "managerA"),
                         "drafts are per instance")

    def test_same_second_messages_do_not_collide(self):
        backend = observer_data.Backend(self.home)
        first, second = backend.send("workerA1", "first"), backend.send("workerA1", "second")
        self.assertNotEqual(first["path"], second["path"])
        self.assertIn("first", Path(first["path"]).read_text(encoding="utf-8"))
        self.assertIn("second", Path(second["path"]).read_text(encoding="utf-8"))

    def test_send_rejects_empty(self):
        with self.assertRaises(ValueError):
            observer_data.Backend(self.home).send("workerA1", "   ")

    def test_send_has_no_upper_limit_but_checks_the_number(self):
        """No upper limit on budget (as much as the user wants); only integers of at least 0 are accepted."""
        backend = observer_data.Backend(self.home)
        answer = backend.send("workerA1", "to be passed many hops", budget=250)
        self.assertIn("budget: 250\n", Path(answer["path"]).read_text(encoding="utf-8"))
        for bad in (-1, 2.5, "6", None, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                backend.send("workerA1", "must not be written", budget=bad)

    def test_send_without_watch_is_still_ok(self):
        """A helper feature must tolerate "could not nudge": with watch not running, sending still succeeds, just without a nudge."""
        answer = observer_data.Backend(self.home).send("workerA1", "hello")
        self.assertTrue(answer["ok"])
        self.assertFalse(answer["woke"])

    def test_send_wake_off_falls_back_to_polling(self):
        self._fake_watch()
        answer = observer_data.Backend(self.home).send("workerA1", "no rush", wake=False)
        self.assertFalse(answer["woke"])
        self.assertFalse((self.home / "poked").exists(), "with the switch off it must not nudge")

    def test_budget_zero_does_not_poke(self):
        """`budget: 0` = FYI only, no wake: a nudge would spin for nothing, so none."""
        self._fake_watch()
        answer = observer_data.Backend(self.home).send("workerA1", "just FYI", budget=0)
        self.assertFalse(answer["woke"])
        self.assertFalse((self.home / "poked").exists())

    def test_send_pokes_the_instance(self):
        self._fake_watch()
        answer = observer_data.Backend(self.home).send("workerA1", "work")
        self.assertTrue(answer["woke"])
        self.assertTrue(self._wait(self.home / "poked"), "watch should be asked to scan at once")

    def test_unknown_instance(self):
        backend = observer_data.Backend(self.home)
        for call in (lambda: backend.events("missing-é"), lambda: backend.preview("missing-é"),
                     lambda: backend.send("missing-é", "hello")):
            with self.assertRaises(observer_data.NotFound):
                call()


class MessageTest(Base):
    """User messages: where the body comes from and how it folds."""

    def wake(self, files, text: str = "inbox has files") -> dict:
        self.append(self.boss, "user_message", {"text": text, "files": files, "attempt": 0})
        return observer_data.Backend(self.home).events("managerA")["events"][-1]

    def test_body_from_inbox_and_head_stripped(self):
        (self.boss / "inbox" / "0001.md").write_text(
            "to: managerA\nfrom: @user\nbudget: 6\n\nline one\nline two\n", encoding="utf-8")
        body = by_kind(self.wake(["0001.md"]), "file")[0]
        self.assertEqual(body["source"], "inbox")
        self.assertEqual((body["from"], body["budget"]), ("You", 6))
        self.assertEqual(body["folded"], "[file 0001.md · 2 lines]")
        self.assertIn("line one\n    line two", body["text"])
        self.assertNotIn("budget: 6", body["text"], "routing headers should not be shown")

    def test_body_prefers_draft(self):
        answer = observer_data.Backend(self.home).send("managerA", "the sentence I sent")
        name = answer["message"]["name"]          # by now the file has been moved or deleted by the model
        body = by_kind(self.wake([name]), "file")[0]
        self.assertEqual(body["source"], "draft")
        self.assertEqual(body["lines"], 2, "one title line + one body line")
        self.assertIn("the sentence I sent", body["text"])
        self.assertEqual(body["folded"], "[file %s · 1 line]" % name)

    def test_missing_body_is_stated(self):
        body = by_kind(self.wake(["9999.md"]), "file")[0]
        self.assertEqual(body["source"], "missing")
        self.assertIn("content unavailable", body["text"])
        self.assertEqual(body["folded"], "[file 9999.md · 0 lines]")

    def test_body_moved_to_read_is_still_found(self):
        """After reading, the model moves messages into inbox/read/: look there by file name too, and still give the body."""
        (self.boss / "inbox" / "read").mkdir(exist_ok=True)
        (self.boss / "inbox" / "read" / "0007.md").write_text("from: w1\nbudget: 2\n\nbody of a moved message\n",
                                                                encoding="utf-8")
        body = by_kind(self.wake(["0007.md"]), "file")[0]
        self.assertEqual(body["source"], "read")
        self.assertIn("body of a moved message", body["text"])
        whole = observer_data.message_file(self.boss, "0007.md")
        self.assertEqual(whole["source"], "read")
        self.assertIn("budget: 2", whole["text"])
        self.assertEqual(whole["budget"], 2)

    def test_inbox_wins_over_read(self):
        (self.boss / "inbox" / "read").mkdir(exist_ok=True)
        (self.boss / "inbox" / "read" / "0008.md").write_text("old\n", encoding="utf-8")
        (self.boss / "inbox" / "0008.md").write_text("new\n", encoding="utf-8")
        body = by_kind(self.wake(["0008.md"]), "file")[0]
        self.assertEqual(body["source"], "inbox")
        self.assertIn("new", body["text"])

    def test_illegal_name_is_not_read(self):
        body = by_kind(self.wake(["../outside.md"]), "file")[0]
        self.assertEqual(body["source"], "invalid")
        self.assertIn("invalid file name", body["text"])

    def test_long_body_truncated(self):
        (self.boss / "inbox" / "big.md").write_text("a" * 5000, encoding="utf-8")
        body = by_kind(self.wake(["big.md"]), "file")[0]
        self.assertTrue(body["truncated"])
        self.assertLess(len(body["text"]), 5000, "the body should be truncated")

    def test_many_files_capped(self):
        names = [f"{i:04d}.md" for i in range(12)]
        for name in names:
            (self.boss / "inbox" / name).write_text(f"body of {name}\n", encoding="utf-8")
        event = self.wake(names)
        self.assertEqual(len(by_kind(event, "file")), observer_data.MESSAGE_FILES_MAX)
        self.assertIn("2 more files not shown", blocks_text(event))

    def test_render_event_alone_still_works(self):
        blocks = observer_data.render_event({"seq": 1, "ts": 0, "type": "user_message",
                                             "payload": {"text": "wake", "files": ["0001.md"]}})
        self.assertEqual(blocks[1]["source"], "missing")     # no inst given, no looking on disk
        self.assertIn("content unavailable", blocks[1]["text"])

    def test_thinking_folds_to_one_line(self):
        self.answer(self.boss, "short")
        event = observer_data.Backend(self.home).events("managerA")["events"][-1]
        thought = by_kind(event, "thinking")[0]
        self.assertTrue(thought["fold"])
        self.assertEqual(thought["folded"], "[thought · 1 line]")
        self.assertEqual(thought["provider"], "deepseek")
        self.assertIn(THINKING, thought["text"])
        self.assertFalse(by_kind(event, "text")[0]["fold"])

    def test_long_text_folds(self):
        self.answer(self.boss, "\n".join(f"line {i}" for i in range(20)))
        event = observer_data.Backend(self.home).events("managerA")["events"][-1]
        text = by_kind(event, "text")[0]
        self.assertTrue(text["fold"])
        self.assertEqual((text["folded"], text["lines"]), ("[text · 20 lines]", 20))

    def test_tool_result_folds_and_marks_errors(self):
        self.append(self.boss, "tool_result", {"tool_use_id": "c1", "inline": "a\nb\nc",
                                               "is_error": True, "name": "bash", "exit": 1})
        result = by_kind(observer_data.Backend(self.home).events("managerA")["events"][-1],
                         "tool_result")[0]
        self.assertEqual(result["folded"], "[result · 3 lines · error]")
        self.assertTrue(result["is_error"])
        self.assertEqual(result["exit"], 1)
        self.assertEqual(result["tool_use_id"], "c1", "the pairing key should reach the display side as is")

    def test_tool_result_without_id_does_not_invent_one(self):
        """Old events without tool_use_id: give None as is; the display side decides its fallback."""
        self.append(self.boss, "tool_result",
                    {"inline": "x", "is_error": False, "name": "bash", "exit": 0})
        result = by_kind(observer_data.Backend(self.home).events("managerA")["events"][-1],
                         "tool_result")[0]
        self.assertIsNone(result["tool_use_id"])

    def test_tool_use_shows_description_first(self):
        self.append(self.boss, "assistant_message", {"blocks": [
            {"kind": "tool_use", "id": "c1", "name": "bash",
             "input": {"description": "see what is in the dir", "command": "ls", "timeout": 10}}]})
        call = by_kind(observer_data.Backend(self.home).events("managerA")["events"][-1],
                       "tool_use")[0]
        self.assertEqual(call["folded"], "[bash] see what is in the dir")
        self.assertEqual(call["description"], "see what is in the dir")
        self.assertTrue(call["text"].startswith("  → bash  see what is in the dir"))
        self.assertNotIn('"description"', call["text"], "the expanded arguments do not repeat it")
        self.assertIn('"command": "ls"', call["text"])

    def test_tool_use_without_description_falls_back(self):
        self.append(self.boss, "assistant_message", {"blocks": [
            {"kind": "tool_use", "id": "c2", "name": "other", "input": {"x": 1}}]})
        call = by_kind(observer_data.Backend(self.home).events("managerA")["events"][-1],
                       "tool_use")[0]
        self.assertEqual(call["folded"], '[other] {"x": 1}')
        self.assertNotIn("description", call)


class InboxTest(Base):
    """`/inbox`: what is left now, who sent it, whether it is in the log."""

    def test_lists_files_with_body_and_state(self):
        (self.boss / "inbox" / "0001.md").write_text(
            "to: managerA\nfrom: peer\nbudget: 3\n\nbody\n", encoding="utf-8")
        (self.boss / "inbox" / "ERROR.md").write_text("# something failed\n", encoding="utf-8")
        (self.boss / "inbox" / "read").mkdir()
        (self.boss / "inbox" / "read" / "0000.md").write_text("moved away long ago\n", encoding="utf-8")

        snapshot = observer_data.Backend(self.home).inbox("managerA")
        self.assertEqual(snapshot["count"], 2)
        (self.boss / "inbox" / "done").mkdir()                        # the old dir from before the rename: counted too
        (self.boss / "inbox" / "done" / "old.md").write_text("moved away even earlier\n", encoding="utf-8")
        snapshot = observer_data.Backend(self.home).inbox("managerA")
        self.assertEqual(snapshot["read_count"], 2, "read (with the old done) is only counted")
        rows = {row["name"]: row for row in snapshot["files"]}
        self.assertNotIn("0000.md", rows, "things in read are not listed")
        self.assertEqual(rows["0001.md"]["state"], "unread")
        self.assertEqual(rows["0001.md"]["from"], "peer")
        self.assertEqual(rows["0001.md"]["budget"], 3)
        self.assertTrue(rows["0001.md"]["wakes"])
        self.assertEqual(rows["0001.md"]["text"], "body")
        self.assertEqual(rows["ERROR.md"]["kind"], "error")

    def test_wake_read_and_archived_are_distinct(self):
        message = "from: peer\n\nnew task\n"
        (self.boss / "inbox" / "0001.md").write_text(message, encoding="utf-8")
        backend = observer_data.Backend(self.home)
        row = backend.inbox("managerA")["files"][0]
        self.assertEqual(row["state"], "unread")
        self.assertFalse(row["in_log"])
        self.append(self.boss, "user_message", {"text": "wake", "files": ["0001.md"], "attempt": 0})
        row = backend.inbox("managerA")["files"][0]
        self.assertEqual(row["state"], "unread")
        self.assertTrue(row["in_log"])
        self.assertEqual(row["kind"], "peer")
        self.append(self.boss, "assistant_message", {"blocks": [{"kind": "tool_use", "name": "bash", "id": "t1",
                                                                 "input": {"command": 'for f in inbox/*.md; do [ ! -f "$f" ] || { cat "$f"; }; done'}}]})
        self.assertEqual(backend.inbox("managerA")["files"][0]["state"], "unread", "no result, so it cannot count")
        self.append(self.boss, "tool_result", {"tool_use_id": "t1", "inline": message, "is_error": False})
        snapshot = backend.inbox("managerA")
        self.assertEqual(snapshot["files"][0]["state"], "read_pending")
        self.assertEqual(snapshot["read_count"], 0)
        self.assertEqual(STEP.archive_read(self.boss, STEP.Log(self.boss).events), ["0001.md"])
        snapshot = backend.inbox("managerA")
        self.assertEqual((snapshot["files"], snapshot["read_count"]), ([], 1))

    def test_inbox_uses_overflow_tool_result_without_expanding_conversation(self):
        message = "from: peer\n\nstart tomorrow\n"
        (self.boss / "inbox" / "0001.md").write_text(message, encoding="utf-8")
        self.append(self.boss, "user_message", {"text": "wake", "files": ["0001.md"], "attempt": 0})
        with patch.object(STEP, "MAX_EVENT_BYTES", 1):
            self.append(self.boss, "tool_result", {"tool_use_id": "t1", "name": "bash",
                                                   "inline": message, "is_error": False})
        _, events, conn = observer_data.read_conversation(self.boss)
        conn.close()
        self.assertTrue(events[-1]["payload"]["_blob_ref"])
        snapshot = observer_data.Backend(self.home).inbox("managerA")
        self.assertEqual(snapshot["files"][0]["state"], "read_pending")
        self.assertEqual(STEP.archive_read(self.boss, STEP.Log(self.boss).events), ["0001.md"])

    def test_lean_bash_nonzero_still_shows_read_pending(self):
        message = "from: peer\n\nseen it\n"
        (self.boss / "inbox" / "0001.md").write_text(message, encoding="utf-8")
        self.append(self.boss, "user_message", {"text": "wake", "files": ["0001.md"]})
        self.append(self.boss, "tool_result", {"tool_use_id": "t1", "name": "mcp:lean.bash",
                                               "inline": json.dumps({"content": [
                                                   {"type": "text", "text": "exit=128\n" + message}]}),
                                               "is_error": True})
        row = observer_data.Backend(self.home).inbox("managerA")["files"][0]
        self.assertEqual(row["state"], "read_pending")
        self.assertEqual(STEP.archive_read(self.boss, STEP.Log(self.boss).events), ["0001.md"])

    def test_claude_bash_nonzero_still_shows_read_pending(self):
        message = "from: peer\n\nseen it\n"
        (self.boss / "inbox" / "0001.md").write_text(message, encoding="utf-8")
        self.append(self.boss, "user_message", {"text": "wake", "files": ["0001.md"]})
        self.append(self.boss, "tool_result", {"tool_use_id": "t1", "name": "Bash",
                                               "inline": "Exit code 2\n" + message, "is_error": True})
        row = observer_data.Backend(self.home).inbox("managerA")["files"][0]
        self.assertEqual(row["state"], "read_pending")
        self.assertEqual(STEP.archive_read(self.boss, STEP.Log(self.boss).events), ["0001.md"])

    def test_historical_auto_read_note_hidden_but_cursor_advances(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": []})
        self.append(self.boss, "user_note", {"kind": "auto_read", "text": "archived"})
        snapshot = observer_data.Backend(self.home).events("managerA", after=1)
        self.assertEqual((snapshot["events"], snapshot["last_seq"]), ([], 2))
        self.assertEqual(len(STEP.Log(self.boss).events), 2, "old logs are not deleted")

    def test_budget_zero_does_not_wake(self):
        (self.boss / "inbox" / "notice.md").write_text("budget: 0\n\njust an FYI\n", encoding="utf-8")
        row = observer_data.Backend(self.home).inbox("managerA")["files"][0]
        self.assertEqual(row["budget"], 0)
        self.assertFalse(row["wakes"])

    def test_own_message_is_kind_user(self):
        observer_data.Backend(self.home).send("managerA", "what I said")
        row = observer_data.Backend(self.home).inbox("managerA")["files"][0]
        self.assertEqual(row["kind"], "user")
        self.assertEqual(row["state"], "unread")


class ContextTest(Base):
    """`/context`: chars of the three parts + the two estimates, with and without an anchor."""

    def test_parts_and_estimate_without_anchor(self):
        # Tool declarations live with ④ in the instance's adapter/tools/; elsewhere they do not count
        (self.boss / "adapter" / "tools").mkdir(parents=True)
        (self.boss / "adapter" / "tools" / "bash.json").write_text('{"name": "bash"}', encoding="utf-8")
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        reading = observer_data.Backend(self.home).context("managerA")
        self.assertIsNone(reading["pinned"], "the fake adapter gives no usage, so no exact anchor")
        self.assertGreater(reading["parts"]["system"]["chars"], 0)
        self.assertEqual(reading["parts"]["tools"]["chars"], len('{"name": "bash"}'))
        self.assertGreater(reading["parts"]["events"]["chars"], 0)
        self.assertEqual(reading["parts"]["total"]["chars"],
                         sum(reading["parts"][k]["chars"] for k in ("system", "tools", "events")))
        self.assertEqual(reading["estimate_tokens"],
                         round(reading["parts"]["total"]["chars"] / observer_data.CHARS_PER_TOKEN))
        self.assertEqual(reading["chars_per_token"], observer_data.CHARS_PER_TOKEN)

    def test_anchor_from_usage(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        self.answer(self.boss, "answer", prompt=1000, tokens=1010)
        self.append(self.boss, "tool_result", {"tool_use_id": "c1", "inline": "x" * 300,
                                               "is_error": False, "name": "bash", "exit": 0})
        reading = observer_data.Backend(self.home).context("managerA")
        self.assertEqual(reading["pinned"]["seq"], 2)
        self.assertEqual(reading["pinned"]["prompt_tokens"], 1000)
        self.assertEqual(reading["added_chars"], 300, "chars added after the anchor")
        self.assertEqual(reading["estimate_tokens"],
                         1000 + round(300 / observer_data.CHARS_PER_TOKEN))

    # ── the roster (roster.py) uses the observer's measure ──

    def roster_reading(self, inst: Path):
        spec = importlib.util.spec_from_file_location("roster_d183", REPO / "instance" / "runtime" / "roster.py")
        roster = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(roster)
        return roster.context_tokens(inst)

    def assert_same_as_roster(self):
        reading = observer_data.Backend(self.home).context("managerA")
        shown = reading["estimate_tokens"] if reading["events"] else 0      # page: shows 0 with no events at all
        self.assertEqual(self.roster_reading(self.boss), shown)
        return reading

    def test_roster_matches_without_anchor(self):
        (self.boss / "adapter" / "tools").mkdir(parents=True)
        (self.boss / "adapter" / "tools" / "bash.json").write_text('{"name": "bash"}', encoding="utf-8")
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        self.answer(self.boss, "only the turn total reported", tokens=5000)           # no prompt_tokens: not an anchor
        self.append(self.boss, "assistant_message", {"blocks": [
            {"kind": "tool_use", "id": "c1", "name": "shell", "input": {"command": "ls -la"}}]})
        self.append(self.boss, "tool_result", {"tool_use_id": "c1", "inline": "y" * 700, "is_error": False})
        self.append(self.boss, "user_note", {"kind": "subagent", "text": "not sent to the model"})
        reading = self.assert_same_as_roster()
        self.assertIsNone(reading["pinned"]["prompt_tokens"])
        self.assertEqual(reading["estimate_tokens"],
                         round(reading["parts"]["total"]["chars"] / observer_data.CHARS_PER_TOKEN))

    def test_roster_matches_with_anchor_then_total_only(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        self.answer(self.boss, "answer", prompt=1000, tokens=1010)
        self.append(self.boss, "tool_result", {"tool_use_id": "c1", "inline": "x" * 300, "is_error": False})
        self.answer(self.boss, "end of turn carries only the total", tokens=9999)              # this later one has no prompt: the anchor stays the earlier one
        reading = self.assert_same_as_roster()
        self.assertEqual(reading["pinned"]["prompt_tokens"], 1000)
        self.assertGreater(reading["estimate_tokens"], 1000 + 100)

    def test_roster_matches_empty_conversation(self):
        self.assertEqual(self.assert_same_as_roster()["events"], 0)

    # ── a conversation replaced at the next wake: expired ──

    def age_log(self, inst: Path, minutes: float) -> None:
        conn = sqlite3.connect(inst / "local" / "events.db")
        conn.execute("UPDATE events SET ts = ts - ?", (int(minutes * 60),))
        conn.commit()
        conn.close()

    def test_not_expired_while_fresh(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        self.age_log(self.boss, 10)
        self.assertFalse(observer_data.Backend(self.home).context("managerA")["expired"])

    def test_empty_conversation_is_not_expired(self):
        self.assertFalse(observer_data.Backend(self.home).context("managerA")["expired"])

    def test_expired_past_ttl(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        self.answer(self.boss, "answer", prompt=1000, tokens=1010)
        self.age_log(self.boss, 51)
        reading = observer_data.Backend(self.home).context("managerA")
        self.assertTrue(reading["expired"])
        self.assertEqual(reading["pinned"]["prompt_tokens"], 1000)      # the old conversation's number is still given; display is the front end's business

    def test_ttl_from_the_instances_runtime(self):
        (self.boss / "runtime").mkdir(exist_ok=True)
        (self.boss / "runtime" / "run.py").write_text("SESSION_TTL_MINUTES = 5\n", encoding="utf-8")
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        self.age_log(self.boss, 6)
        reading = observer_data.Backend(self.home).context("managerA")
        self.assertEqual(reading["ttl_minutes"], 5)
        self.assertTrue(reading["expired"])

    def test_expired_after_fresh_or_retired(self):
        self.append(self.boss, "user_message", {"text": "wake", "files": [], "attempt": 0})
        (self.boss / "local" / "fresh").write_text("", encoding="utf-8")
        self.assertTrue(observer_data.Backend(self.home).context("managerA")["expired"])
        (self.boss / "local" / "fresh").unlink()
        self.append(self.boss, "user_note", {"kind": "retired", "next": "x", "text": "retired"})
        self.assertTrue(observer_data.Backend(self.home).context("managerA")["expired"])

    def test_error_and_note_are_not_counted_for_the_model(self):
        self.append(self.boss, "error", {"class": "transient", "message": "x" * 500})
        self.append(self.boss, "user_note", {"kind": "retired", "text": "y" * 500})
        reading = observer_data.Backend(self.home).context("managerA")
        self.assertEqual(reading["parts"]["events"]["chars"], 0,
                         "error / user_note are not sent to the model and must not count in the context")

    def test_draft_rolls_over(self):
        max_lines, keep = observer_data.DRAFT_MAX, observer_data.DRAFT_KEEP
        observer_data.DRAFT_MAX, observer_data.DRAFT_KEEP = 5, 2
        try:
            for i in range(7):
                observer_data.append_draft(self.home, {"ts": i, "instance": "managerA",
                                                       "name": f"{i}.md", "from": "user",
                                                       "budget": 6, "text": str(i)})
            kept = observer_data.read_draft(self.home)
            self.assertLessEqual(len(kept), 5, "drafts must not grow forever")
            self.assertEqual(kept[-1]["name"], "6.md", "the last one must be kept")
        finally:
            observer_data.DRAFT_MAX, observer_data.DRAFT_KEEP = max_lines, keep


class WatchSwitch(Base):
    """Starting/pausing watch: really start a watch.py process, and stop it afterwards."""

    def test_start_watch_needs_the_script(self):
        """No watch.py in the global dir: one sentence, no crash."""
        answer = observer_data.Backend(self.home).start_watch()
        self.assertFalse(answer["ok"])
        self.assertIn("watch.py", answer["error"])

    def test_start_watch_then_stop(self):
        """Put the real watch.py into the global dir: it starts (pid file written) and stops."""
        shutil.copy2(REPO / "instance" / "watch.py", self.home / "watch.py")
        self.addCleanup(lambda: observer_data.Backend(self.home).stop_watch())
        answer = observer_data.Backend(self.home).start_watch()
        self.assertTrue(answer["ok"], answer)
        self.assertTrue(observer_data.watch_state(self.home)["running"])
        self.assertTrue(observer_data.Backend(self.home).stop_watch()["ok"])
        self.assertFalse(observer_data.watch_state(self.home)["running"])


class StateInterrupted(Base):
    """The file says "running" but the instance is not: the observer reports interrupted, like the roster."""

    def _seed_lock_pool(self):
        """Give the global dir the real get_lock.py and an empty lock pool: locks can be asked about, and nobody holds any."""
        shutil.copy2(REPO / "instance" / "get_lock.py", self.home / "get_lock.py")
        slots = self.home / "slots"
        slots.mkdir()
        for n in ("0", "1", "2"):
            (slots / f"{n}.lock").write_text("")

    def test_request_without_lock_is_interrupted(self):
        """status=request without holding the concurrency lock → interrupted, not repeating request."""
        (self.boss / observer_data.POINTER_HOME).write_text(str(self.home) + "\n")
        self._seed_lock_pool()
        self.status(self.boss, "request")
        self.assertEqual(observer_data.instance_state(self.boss)["state"], "interrupted")

    def test_request_without_lock_info_falls_back_to_pid(self):
        """When locks cannot be asked (no get_lock.py), fall back to run.pid, like the roster: a live pid still means request."""
        (self.boss / observer_data.POINTER_HOME).write_text(str(self.home) + "\n")
        self.status(self.boss, "request")
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(self.boss)])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        (self.boss / observer_data.RUN_PID).write_text(str(proc.pid) + "\n")
        self.assertEqual(observer_data.instance_state(self.boss)["state"], "request")

    def test_stale_snapshot_is_rechecked(self):
        """The moment of waking: the snapshot was taken before the lock was taken (the old snapshot lacks it) while status is already request: recheck once,
        so "interrupted" no longer flashes. The lock answer at recheck time is faked here (by then it is held)."""
        (self.boss / observer_data.POINTER_HOME).write_text(str(self.home) + "\n")
        self.status(self.boss, "request")
        calls = []

        def fake_holders(home):
            calls.append(home)
            return {str(self.boss)}             # at recheck: the lock is held

        orig = observer_data.lock_holders
        observer_data.lock_holders = fake_holders
        self.addCleanup(setattr, observer_data, "lock_holders", orig)
        state = observer_data.instance_state(self.boss, holders=set())   # old snapshot: nobody holds it
        self.assertEqual(state["state"], "request")
        self.assertTrue(calls, "a suspected interruption must be rechecked once")

    def test_other_states_kept(self):
        """Not a running state: no lock check, as is."""
        self.status(self.boss, "idle")
        self.assertEqual(observer_data.instance_state(self.boss)["state"], "idle")


class FreshAction(Base):
    """An instance's "new conversation": runs its `ops.py fresh`, the mark lands in `local/fresh`."""

    def test_fresh_needs_ops(self):
        """No ops.py in the instance: one sentence, no crash."""
        answer = observer_data.Backend(self.home).fresh_instance("managerA")
        self.assertFalse(answer["ok"])
        self.assertIn("ops.py", answer["error"])

    def test_fresh_writes_the_mark(self):
        """Put in the real ops.py and the roster.py it needs: it runs and writes the mark (the conversation switches only at the next wake)."""
        for name in ("ops.py", "roster.py"):
            shutil.copy2(REPO / "instance" / "runtime" / name, self.boss / name)
        (self.boss / "local" / "manager").write_text(str(self.home) + "\n", encoding="utf-8")
        self.assertFalse((self.boss / "local" / "fresh").exists())
        answer = observer_data.Backend(self.home).fresh_instance("managerA")
        self.assertTrue(answer["ok"], answer)
        self.assertTrue((self.boss / "local" / "fresh").is_file())


class Attention(Base):
    """An instance asks the user to take a look: really written by `ops.py attention`, read by the tree endpoint, cleared by `seen`."""

    def setUp(self):
        super().setUp()
        for name in ("ops.py", "roster.py"):
            shutil.copy2(REPO / "instance" / "runtime" / name, self.worker / name)
        (self.worker / "local" / "home").write_text(str(self.home) + "\n", encoding="utf-8")
        (self.worker / "local" / "manager").write_text(str(self.boss) + "\n", encoding="utf-8")

    def ask(self, *words):
        return subprocess.run([sys.executable, str(self.worker / "ops.py"), "attention", *words],
                              capture_output=True, text=True)

    def row(self, name):
        return next(i for i in observer_data.Backend(self.home).tree()["instances"] if i["name"] == name)

    def test_tree_carries_the_mark_only_for_that_instance(self):
        self.assertIsNone(self.row("workerA1")["attention"])
        before = {p: p.read_bytes() for p in self.worker.rglob("*") if p.is_file()}
        r = self.ask("the dataset path", "needs your confirmation\nnot the second line")        # several words with a newline: joined into one line
        self.assertEqual(r.returncode, 0, r.stderr)
        mark = self.row("workerA1")["attention"]
        self.assertEqual(mark["text"], "the dataset path needs your confirmation not the second line")
        self.assertAlmostEqual(mark["ts"], time.time(), delta=30)
        self.assertIsNone(self.row("managerA")["attention"])
        after = {p: p.read_bytes() for p in self.worker.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
        self.assertEqual({p: b for p, b in before.items() if "__pycache__" not in p.parts}, after)   # not one instance file touched
        self.assertEqual(len(list((self.home / "attention").glob("*.json"))), 1)

    def test_asking_again_overwrites_instead_of_piling_up(self):
        self.ask("first time")
        self.ask("second time")
        self.assertEqual(len(list((self.home / "attention").glob("*.json"))), 1)
        self.assertEqual(self.row("workerA1")["attention"]["text"], "second time")

    def test_seen_clears_it(self):
        self.ask("come take a look")
        backend = observer_data.Backend(self.home)
        self.assertEqual(backend.seen("workerA1"), {"ok": True, "instance": "workerA1", "cleared": True})
        self.assertIsNone(self.row("workerA1")["attention"])
        self.assertEqual(list((self.home / "attention").glob("*.json")), [])
        self.assertEqual(backend.seen("workerA1")["cleared"], False)       # no mark still counts as success
        with self.assertRaises(observer_data.NotFound):
            backend.seen("no-such-instance")

    def test_reading_the_tree_never_clears(self):
        self.ask()                                                          # a note is optional
        for _ in range(3):
            self.assertEqual(self.row("workerA1")["attention"]["text"], "")
        observer_data.Backend(self.home).events("workerA1")                 # reading its conversation does not clear it: the user must click in
        self.assertIsNotNone(self.row("workerA1")["attention"])

    def test_broken_files_are_skipped(self):
        (self.home / "attention").mkdir()
        (self.home / "attention" / "junk.json").write_text("not JSON", encoding="utf-8")
        (self.home / "attention" / "nopath.json").write_text("{}", encoding="utf-8")
        self.assertIsNone(self.row("workerA1")["attention"])

    def test_only_for_oneself(self):
        r = subprocess.run([sys.executable, str(self.worker / "ops.py"), "attention", "--raw"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


class PushedFiles(Base):
    """Files instances push to the user: really written by `ops.py push`; the backend lists / reads / deletes."""

    def setUp(self):
        super().setUp()
        for name in ("ops.py", "roster.py"):
            shutil.copy2(REPO / "instance" / "runtime" / name, self.worker / name)
        (self.worker / "local" / "home").write_text(str(self.home) + "\n", encoding="utf-8")
        (self.worker / "local" / "manager").write_text(str(self.boss) + "\n", encoding="utf-8")
        self.work = self.root / "work"
        self.work.mkdir()

    def push(self, name, body, *note):
        path = self.work / name
        path.write_bytes(body)
        return subprocess.run([sys.executable, str(self.worker / "ops.py"), "push", str(path), *note],
                              capture_output=True, text=True)

    def test_push_then_list_read_delete(self):
        self.assertEqual(observer_data.Backend(self.home).files(), {"files": [], "count": 0, "total_bytes": 0})
        self.assertEqual(self.push("notes.md", "# Summary\nConverged.\n".encode(), "round three", "summary").returncode, 0)
        time.sleep(1.1)                                         # ids sort by second: wait a second so the order is clear
        self.assertEqual(self.push("loss.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 20).returncode, 0)
        backend = observer_data.Backend(self.home)
        listing = backend.files()
        self.assertEqual([f["name"] for f in listing["files"]], ["loss.png", "notes.md"])      # newest first
        png, notes = listing["files"]
        self.assertEqual((png["kind"], notes["kind"]), ("image", "text"))
        self.assertEqual((notes["from"], notes["note"]), ("workerA1", "round three summary"))
        self.assertEqual(listing["total_bytes"], png["size"] + notes["size"])
        self.assertEqual(backend.tree()["files"], {"count": 2, "latest": png["id"]})
        self.assertEqual(backend.pushed(notes["id"])["text"], "# Summary\nConverged.\n")
        self.assertIsNone(backend.pushed(png["id"])["text"])                      # no text for images
        meta, path, mime = backend.pushed_raw(png["id"])
        self.assertEqual((mime, path.read_bytes()[:4]), ("image/png", b"\x89PNG"))
        self.assertEqual(backend.pushed_raw(notes["id"])[2], "application/octet-stream")   # raw content of text is served only as a binary stream
        self.assertTrue(backend.delete_file(notes["id"])["ok"])
        self.assertEqual([f["name"] for f in backend.files()["files"]], ["loss.png"])
        self.assertTrue((self.work / "notes.md").is_file())                       # the copy is deleted, the original stays
        self.assertEqual(backend.delete_all_files(), {"ok": True, "removed": 1})
        self.assertEqual(backend.tree()["files"], {"count": 0, "latest": None})

    def test_it_is_a_snapshot(self):
        self.push("a.txt", b"v1\n")
        (self.work / "a.txt").write_text("v2\n", encoding="utf-8")
        backend = observer_data.Backend(self.home)
        self.assertEqual(backend.pushed(backend.files()["files"][0]["id"])["text"], "v1\n")

    def test_html_is_only_ever_text(self):
        self.push("page.html", b"<script>alert(1)</script>")
        backend = observer_data.Backend(self.home)
        f = backend.files()["files"][0]
        self.assertEqual(f["kind"], "text")
        self.assertEqual(backend.pushed_raw(f["id"])[2], "application/octet-stream")

    def test_binary_and_pdf_kinds(self):
        self.push("model.bin", b"\x00\x01\x02" * 50)
        time.sleep(1.1)
        self.push("report.pdf", b"%PDF-1.7 ...")
        kinds = {f["name"]: f["kind"] for f in observer_data.Backend(self.home).files()["files"]}
        self.assertEqual(kinds, {"model.bin": "other", "report.pdf": "pdf"})

    def test_long_text_is_cut_for_the_popup(self):
        self.push("big.log", b"x" * (observer_data.FILE_PREVIEW_MAX + 10))
        backend = observer_data.Backend(self.home)
        shown = backend.pushed(backend.files()["files"][0]["id"])
        self.assertTrue(shown["truncated"])
        self.assertEqual(len(shown["text"]), observer_data.FILE_PREVIEW_MAX)

    def test_refuses_too_big_missing_and_directories(self):
        big = self.work / "huge.bin"
        with open(big, "wb") as f:
            f.truncate(20 * 1024 * 1024 + 1)                                     # sparse file: 1 byte over the limit
        r = subprocess.run([sys.executable, str(self.worker / "ops.py"), "push", str(big)], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("at most 20.0 MB", r.stderr)
        for target in (str(self.work / "missing.txt"), str(self.work)):
            r = subprocess.run([sys.executable, str(self.worker / "ops.py"), "push", target], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0, target)
        self.assertEqual(observer_data.Backend(self.home).files()["count"], 0)
        self.assertEqual(subprocess.run([sys.executable, str(self.worker / "ops.py"), "push"],
                                        capture_output=True, text=True).returncode, 2)

    def test_ids_that_are_not_ids_are_not_paths(self):
        backend = observer_data.Backend(self.home)
        for bad in ("../../config.toml", "..", "", "20261012-010000-zzzzzzzz", "20261012-010000-aaaaaaaa/../x"):
            with self.assertRaises(observer_data.NotFound):
                backend.pushed_raw(bad)
            with self.assertRaises(observer_data.NotFound):
                backend.delete_file(bad)

    def test_half_copied_and_stray_things_are_ignored(self):
        (self.home / "files" / ".20261012-010000-aaaaaaaa").mkdir(parents=True)     # a temp dir copied halfway
        (self.home / "files" / "something-else").mkdir()
        (self.home / "files" / "20261012-010000-bbbbbbbb").mkdir()                  # a valid id but empty inside
        backend = observer_data.Backend(self.home)
        self.assertEqual(backend.files()["count"], 0)
        backend.delete_all_files()
        self.assertTrue((self.home / "files" / "something-else").is_dir())                 # not ours, not deleted


class RegistriesTest(Base):
    """Reading/writing the whole tree's registries and group switches."""

    def setUp(self):
        super().setUp()
        (self.home / observer_data.REGISTRY).write_text(
            'scan = true\n\n[[instance]]\nname = "managerA"\npath = "%s"\nrole = "manager"\n'
            'description = ""\n' % self.boss, encoding="utf-8")

    def scan_of(self, backend, table: str) -> bool:
        rows = backend.registries()["registries"]
        return next(row["scan"] for row in rows if row["path"] == table)

    def test_lists_every_table_with_switch(self):
        rows = observer_data.Backend(self.home).registries()["registries"]
        self.assertEqual(len(rows), 2, "global table + managerA's table")
        self.assertEqual(rows[0]["owner"], "")
        self.assertTrue(rows[0]["scan"], "the global table is on as built by init")
        self.assertEqual(rows[0]["instances"][0]["role"], "manager")
        self.assertEqual(rows[1]["owner"], "managerA")
        self.assertFalse(rows[1]["scan"], "group tables are off by default")
        self.assertEqual([i["name"] for i in rows[1]["instances"]], ["workerA1"])

    def test_set_scan_toggles_a_table(self):
        backend = observer_data.Backend(self.home)
        table = str(self.boss / observer_data.REGISTRY)
        self.assertTrue(backend.set_scan(table, True)["ok"])
        self.assertTrue(self.scan_of(backend, table))
        self.assertTrue(backend.set_scan(table, False)["ok"])
        self.assertFalse(self.scan_of(backend, table))

    def test_set_scan_rejects_paths_outside_the_tree(self):
        answer = observer_data.Backend(self.home).set_scan(str(self.home / "nope.toml"), True)
        self.assertFalse(answer["ok"])

    def test_reports_manager_without_table(self):
        (self.boss / observer_data.REGISTRY).unlink()
        rows = observer_data.Backend(self.home).registries()["registries"]
        self.assertTrue(any("managerA" in p for p in rows[0]["problems"]), rows[0]["problems"])


class HttpTest(Base):
    def setUp(self):
        super().setUp()
        self.status(self.boss, "idle")
        self.append(self.boss, "user_message", {"text": "wake", "files": []})
        self.server = observer_http.serve(self.home, port=0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)


    def handle_error_output(self, exc: Exception) -> str:
        err = io.StringIO()
        try:
            raise exc
        except Exception:
            with contextlib.redirect_stderr(err):
                self.server.handle_error(None, ("127.0.0.1", 0))
        return err.getvalue()

    def test_a_client_that_hung_up_is_not_an_error(self):
        """When the browser closes the page while we still write back: no traceback for `BrokenPipeError` and the like; other exceptions still print."""
        for exc in (BrokenPipeError(32, "Broken pipe"), ConnectionResetError(104, "reset")):
            self.assertEqual(self.handle_error_output(exc), "", type(exc).__name__)
        self.assertIn("ValueError", self.handle_error_output(ValueError("really broken")))

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path: str):
        with urllib.request.urlopen(self.url(path), timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_tree_over_http(self):
        status, body = self.get("/api/tree")
        self.assertEqual(status, 200)
        self.assertEqual([row["name"] for row in body["instances"]], ["managerA", "workerA1"])

    def test_events_and_bad_after(self):
        status, body = self.get("/api/instance/managerA/events?after=0")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 1)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get(f"/api/instance/managerA/events?after={quote('not-a-number')}")
        self.assertEqual(caught.exception.code, 400)

    def test_unknown_instance_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get(f"/api/instance/{quote('missing-é')}/events")
        self.assertEqual(caught.exception.code, 404)
        payload = json.loads(caught.exception.read().decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("missing-é", payload["error"])

    def test_send_over_http(self):
        body = json.dumps({"text": "sent over HTTP"}).encode("utf-8")
        request = urllib.request.Request(self.url("/api/instance/workerA1/send"), data=body,
                                        headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            answer = json.loads(response.read().decode("utf-8"))
        self.assertTrue(answer["ok"])
        self.assertTrue(list((self.worker / "inbox").glob("*user.md")))

    def test_send_rejects_non_bool_wake(self):
        body = json.dumps({"text": "hello", "wake": "yes"}).encode("utf-8")
        request = urllib.request.Request(self.url("/api/instance/workerA1/send"), data=body,
                                        headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 400)

    def test_inbox_and_context_over_http(self):
        (self.boss / "inbox" / "0001.md").write_text("body\n", encoding="utf-8")
        status, body = self.get("/api/instance/managerA/inbox")
        self.assertEqual(status, 200)
        self.assertEqual([row["text"] for row in body["files"]], ["body"])
        status, reading = self.get("/api/instance/managerA/context")
        self.assertEqual(status, 200)
        self.assertIn("estimate_tokens", reading)
        self.assertEqual([b["kind"] for b in self.get("/api/instance/managerA/events")[1]["events"][0]["blocks"]][:1],
                         ["head"])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get(f"/api/instance/{quote('missing-é')}/inbox")
        self.assertEqual(caught.exception.code, 404)

    def test_root_serves_placeholder(self):
        with urllib.request.urlopen(self.url("/"), timeout=10) as response:
            page = response.read().decode("utf-8")
        self.assertIn("observer backend is running", page)

    def test_registries_over_http(self):
        status, body = self.get("/api/registries")
        self.assertEqual(status, 200)
        self.assertEqual([row["owner"] for row in body["registries"]], ["", "managerA"])

    def test_scan_request_validates_body(self):
        body = json.dumps({"path": "/x", "scan": "yes"}).encode("utf-8")
        request = urllib.request.Request(self.url("/api/registry/scan"), data=body,
                                        headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 400)

    def test_json_post_requires_json_content_type(self):
        for path, body in (("/api/instance/workerA1/send", b'{"text": "hi"}'),
                           ("/api/watch/stop", b"{}")):
            request = urllib.request.Request(self.url(path), data=body,
                                             headers={"Content-Type": "text/plain"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=10)
            self.assertEqual(caught.exception.code, 400, path)


class AttachmentTest(HttpTest):
    """Attachments: upload into staging → list / withdraw → sent with a message (attachments moved first, then the message written) → read by path."""

    def upload(self, name: str, data: bytes, inst: str = "workerA1"):
        request = urllib.request.Request(self.url(f"/api/instance/{inst}/upload?name={quote(name)}"),
                                         data=data, method="POST",
                                         headers={"Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def post(self, path: str, payload: dict):
        request = urllib.request.Request(self.url(path), data=json.dumps(payload).encode("utf-8"),
                                         headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def raw(self, path: str) -> tuple:
        with urllib.request.urlopen(self.url(path), timeout=10) as response:
            return response.headers.get("Content-Type"), response.read()

    def test_upload_list_send_read(self):
        a = self.upload("écran.png", b"PNGDATA")
        b = self.upload("../../etc/passwd", b"x")                  # only the last part of the name is kept
        self.assertTrue(a["image"])
        self.assertEqual(b["name"], "passwd")
        listed = self.get("/api/instance/workerA1/uploads")[1]
        self.assertEqual([u["id"] for u in listed["uploads"]], sorted([a["id"], b["id"]]))
        answer = self.post("/api/instance/workerA1/send", {"text": "see the picture", "attachments": [a["id"]]})
        msg = Path(answer["path"])
        body = msg.read_text(encoding="utf-8")
        where = (self.worker / "inbox" / "files" / msg.stem).resolve()
        self.assertIn(f"attach: {where}/écran.png\n", body)
        self.assertTrue(body.endswith("\n\nsee the picture\n"), body)
        self.assertEqual((where / "écran.png").read_bytes(), b"PNGDATA")
        self.assertEqual([u["id"] for u in self.get("/api/instance/workerA1/uploads")[1]["uploads"]], [b["id"]],
                         "the sent one leaves staging, unselected ones stay")
        self.assertEqual(answer["message"]["attachments"][0]["name"], "écran.png")
        self.assertEqual(len(observer_data.visible_files(self.worker / "inbox")), 1, "the attachment dir is not a message")
        mime, data = self.raw(f"/api/instance/workerA1/attachment?path={quote(str(where / 'écran.png'))}")
        self.assertEqual((mime, data), ("image/png", b"PNGDATA"))
        block = observer_data.inbox_file_block(self.worker, msg.name, observer_data.draft_for(self.home, "workerA1"))
        self.assertEqual([x["name"] for x in block["attachments"]], ["écran.png"])
        block = observer_data.inbox_file_block(self.worker, msg.name, {})        # no draft: read from the file headers
        self.assertEqual([x["name"] for x in block["attachments"]], ["écran.png"])
        self.assertIn("see the picture", block["text"])

    def test_full_text_from_draft_keeps_attach_lines(self):
        a = self.upload("a.png", b"x")
        answer = self.post("/api/instance/workerA1/send", {"text": "look", "attachments": [a["id"]]})
        name = Path(answer["path"]).name
        full = observer_data.message_file(self.worker, name, observer_data.draft_for(self.home, "workerA1"))
        self.assertEqual(full["source"], "draft")
        self.assertEqual(full["text"], Path(answer["path"]).read_text(encoding="utf-8"), "the original rebuilt from the draft should match the disk")

    def test_only_attachments_is_fine(self):
        a = self.upload("a.txt", b"hello")
        answer = self.post("/api/instance/workerA1/send", {"text": "  ", "attachments": [a["id"]]})
        self.assertIn(observer_data.WITH_ATTACHMENTS, Path(answer["path"]).read_text(encoding="utf-8"))

    def test_same_name_twice(self):
        a, b = self.upload("p.png", b"1"), self.upload("p.png", b"2")
        answer = self.post("/api/instance/workerA1/send", {"text": "two of them", "attachments": [a["id"], b["id"]]})
        names = sorted(p.name for p in (self.worker / "inbox" / "files" / Path(answer["path"]).stem).iterdir())
        self.assertEqual(names, ["p-2.png", "p.png"])

    def test_unknown_upload_is_refused_and_nothing_written(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post("/api/instance/workerA1/send", {"text": "x", "attachments": ["20260101-000000-deadbeef"]})
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(observer_data.visible_files(self.worker / "inbox"), [])

    def test_delete_upload(self):
        a = self.upload("a.txt", b"hello")
        self.assertTrue(self.post(f"/api/instance/workerA1/uploads/{a['id']}/delete", {})["ok"])
        self.assertEqual(self.get("/api/instance/workerA1/uploads")[1]["count"], 0)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post("/api/instance/workerA1/uploads/..%2F..%2Fx/delete", {})
        self.assertEqual(caught.exception.code, 404)

    def test_attachment_outside_inbox_files_is_404(self):
        secret = self.worker / "IDENTITY.md"
        for path in (str(secret), str(self.worker / "inbox" / "files" / ".." / "..")
                     + "/IDENTITY.md", "relative.png"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.raw(f"/api/instance/workerA1/attachment?path={quote(path)}")
            self.assertEqual(caught.exception.code, 404, path)

    def test_too_big_is_refused(self):
        old = observer_data.UPLOAD_MAX
        observer_data.UPLOAD_MAX = 4
        self.addCleanup(setattr, observer_data, "UPLOAD_MAX", old)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.upload("big.bin", b"12345")
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.get("/api/instance/workerA1/uploads")[1]["count"], 0)

    def test_expired_uploads_are_cleaned(self):
        a = self.upload("a.txt", b"hello")
        folder = self.worker / "inbox" / "files" / ".staging" / a["id"]
        old = time.time() - observer_data.STAGING_TTL - 10
        os.utime(folder, (old, old))
        self.assertEqual(self.get("/api/instance/workerA1/uploads")[1]["count"], 0)
        self.assertFalse(folder.exists())

    def test_attach_head_keeps_the_body(self):
        raw = "to: x\nfrom: boss\nattach: /a/b c.png\nattach: /d.pdf\n\nbody\n"
        head, body = observer_data.message_parts(raw)
        self.assertEqual(body, "body")
        self.assertEqual(observer_data.attach_values(raw), ["/a/b c.png", "/d.pdf"])
        (self.worker / "inbox" / "m.md").write_text(raw, encoding="utf-8")
        entry = observer_data.inbox_entry(self.worker / "inbox" / "m.md", set(), {}, {})
        self.assertEqual([a["name"] for a in entry["attachments"]], ["b c.png", "d.pdf"])
        self.assertFalse(entry["attachments"][0]["exists"])

    def test_receipt_id_and_unknown_header_keep_metadata(self):
        raw = "to: x\nfrom: @system\nbudget: 0\nreceipt-id: err-1\nx-extra: ok\nattach: /a/b.png\n\nboom\n"
        head, body = observer_data.message_parts(raw)
        self.assertEqual(head["from"], "@system")
        self.assertEqual(head["budget"], "0")
        self.assertEqual(head["receipt-id"], "err-1")
        self.assertEqual(body, "boom")
        self.assertEqual(observer_data.attach_values(raw), ["/a/b.png"])
        (self.worker / "inbox" / "ERROR.md").write_text(raw, encoding="utf-8")
        entry = observer_data.inbox_entry(self.worker / "inbox" / "ERROR.md", set(), {}, {})
        self.assertEqual(entry["from"], "System")
        self.assertEqual(entry["budget"], 0)
        self.assertFalse(entry["wakes"])
        # Plain prose starting with "Note:" (no recognized message header) must remain pure body.
        prose = "Note: remember this\n\nparagraph\n"
        self.assertEqual(observer_data.message_parts(prose), ({}, prose.strip()))


class QuotaTest(Base):
    """Quota: repeat the local/quota.json the adapter wrote; without it available=false; same adapter and block borrows the newest one."""

    def quota_file(self, inst, ts, five):
        (inst / "local" / "quota.json").write_text(json.dumps({
            "ts": ts, "source": "claude", "status": "allowed",
            "windows": [{"name": "five_hour", "utilization": five, "resets_at": ts + 100}]}), encoding="utf-8")

    def test_unavailable_is_not_an_error(self):
        out = observer_data.Backend(self.home).quota("workerA1")
        self.assertFalse(out["available"])
        self.assertEqual(out["windows"], [])
        self.assertTrue(out["note"])

    def test_own_snapshot(self):
        now = int(time.time())
        self.quota_file(self.worker, now - 5, 0.5)
        out = observer_data.Backend(self.home).quota("workerA1")
        self.assertTrue(out["available"])
        self.assertIsNone(out["from_instance"])
        self.assertEqual(out["windows"][0]["label"], "5 hours")
        self.assertEqual(out["windows"][0]["utilization"], 0.5)

    def test_borrows_newest_from_same_config(self):
        now = int(time.time())
        for inst in (self.worker, self.boss):
            (inst / "local" / "adapter").write_text("claude\n", encoding="utf-8")
            (inst / "local" / "config").write_text("config1\n", encoding="utf-8")
        self.quota_file(self.worker, now - 500, 0.2)
        self.quota_file(self.boss, now - 5, 0.9)
        out = observer_data.Backend(self.home).quota("workerA1")
        self.assertEqual(out["from_instance"], "managerA")
        self.assertEqual(out["windows"][0]["utilization"], 0.9)

    def use(self, inst, adapter, config):
        (inst / "local" / "adapter").write_text(adapter + "\n", encoding="utf-8")
        (inst / "local" / "config").write_text(config + "\n", encoding="utf-8")

    def test_borrows_across_blocks_of_the_same_account(self):
        """config-manager (Opus) and config-sonnet differ only in model / permissions: same account, same quota."""
        (self.home / "config.toml").write_text(
            '[config-opus]\nadapter = "claude"\nmodel = "opus"\npermission_mode = "bypassPermissions"\nconfig_dir = ""\n\n'
            '[config-sonnet]\nadapter = "claude"\nmodel = "sonnet"\npermission-mode = "x"\n\n'
            '[config-second]\nadapter = "claude"\nmodel = "opus"\nconfig_dir = "/elsewhere"\n', encoding="utf-8")
        self.use(self.worker, "claude", "config-opus")
        self.use(self.boss, "claude", "config-sonnet")
        self.quota_file(self.boss, int(time.time()) - 5, 0.3)
        out = observer_data.Backend(self.home).quota("workerA1")
        self.assertEqual(out["from_instance"], "managerA")
        self.assertEqual(out["windows"][0]["utilization"], 0.3)
        self.use(self.boss, "claude", "config-second")        # another config_dir = another account
        self.assertFalse(observer_data.Backend(self.home).quota("workerA1")["available"])

    def test_per_model_adapter_needs_the_same_model(self):
        (self.home / "config.toml").write_text(
            '[config-a]\nadapter = "agy"\nmodel = "neon"\n\n[config-b]\nadapter = "agy"\nmodel = "hydrogen"\n\n'
            '[config-c]\nadapter = "agy"\nmodel = "neon"\nthinking = "high"\n', encoding="utf-8")
        self.use(self.worker, "agy", "config-a")
        self.use(self.boss, "agy", "config-b")
        self.quota_file(self.boss, int(time.time()), 0.9)
        self.assertFalse(observer_data.Backend(self.home).quota("workerA1")["available"])
        self.use(self.boss, "agy", "config-c")
        self.assertEqual(observer_data.Backend(self.home).quota("workerA1")["from_instance"], "managerA")

    def test_other_config_is_not_borrowed(self):
        (self.boss / "local" / "config").write_text("config2\n", encoding="utf-8")
        self.quota_file(self.boss, int(time.time()), 0.9)
        self.assertFalse(observer_data.Backend(self.home).quota("workerA1")["available"])


class RecruitTest(Base):
    """Recruiting / removing: arguments are checked here first, then handed to the global dir's recruit.py."""

    def test_validation(self):
        b = observer_data.Backend(self.home)
        self.assertIn("absolute path", b.recruit({"path": "rel", "role": "worker"})["error"])
        self.assertIn("role", b.recruit({"path": "/tmp/x", "role": "boss"})["error"])
        self.assertIn("parent manager", b.recruit({"path": "/tmp/x", "role": "worker"})["error"])
        self.assertIn("no manager named", b.recruit({"path": "/tmp/x", "role": "worker", "manager": "nobody"})["error"])
        self.assertIn("bad ", b.recruit({"path": "/tmp/x", "role": "worker", "manager": "managerA",
                                          "name": "--force"})["error"])

    def test_without_recruit_script(self):
        b = observer_data.Backend(self.home)
        out = b.recruit({"path": str(self.root / "w2"), "role": "worker", "manager": "managerA"})
        self.assertFalse(out["ok"])
        self.assertIn("recruit.py", out["error"])
        self.assertFalse(b.remove("workerA1")["ok"])

    def test_args_passed_through(self):
        _write_stub(self.home / "recruit.py", 
            "import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        b = observer_data.Backend(self.home)
        out = b.recruit({"path": str(self.root / "w2"), "role": "worker", "manager": "managerA",
                         "name": "w2", "adapter": "claude"})
        self.assertTrue(out["ok"])
        args = json.loads(out["output"])
        self.assertEqual(args[:2], [str(self.root / "w2"), "--role"])
        self.assertIn("--group", args)
        self.assertEqual(args[args.index("--adapter") + 1], "claude")
        removed = json.loads(b.remove("workerA1", force=True)["output"])
        self.assertEqual(removed[0], "--remove")
        self.assertIn("--force", removed)
        options = b.recruit_options()
        self.assertEqual([m["name"] for m in options["managers"]], ["managerA"])

    def test_recruit_options_lists_adapters_from_help(self):
        """the adapter list comes from the last line of `recruit.py --help`."""
        _write_stub(self.home / "recruit.py",
            "print('usage: ...')\nprint('Adapters in the repository: claude, pi')\n", encoding="utf-8")
        self.assertEqual(observer_data.Backend(self.home).recruit_options()["adapters"], ["claude", "pi"])


class TreeCacheTest(Base):
    """`/api/tree`'s metrics are cached: they must follow changes in the conversation (new events / switch), never giving stale numbers."""

    def test_new_event_shows_up(self):
        b = observer_data.Backend(self.home)
        self.answer(self.worker, "one", tokens=10)
        first = {i["name"]: i for i in b.tree()["instances"]}["workerA1"]
        self.answer(self.worker, "two", tokens=5)
        second = {i["name"]: i for i in b.tree()["instances"]}["workerA1"]
        self.assertEqual((first["events"], first["tokens"]), (1, 10))
        self.assertEqual((second["events"], second["tokens"]), (2, 15))

    def test_old_interrupted_is_not_rechecked(self):
        calls = []
        original = observer_data.lock_holders
        observer_data.lock_holders = lambda home: calls.append(home) or set()
        self.addCleanup(setattr, observer_data, "lock_holders", original)
        self.status(self.worker, "request", age=60)
        self.assertEqual(observer_data.instance_state(self.worker, set())["state"], "interrupted")
        self.assertEqual(calls, [])


class InboxActionTest(Base):
    """The inbox panel's "delete" / "mark read" actions."""

    def test_delete_and_mark_read(self):
        inbox = self.worker / "inbox"
        (inbox / "a.md").write_text("from: @user\n\nhello\n", encoding="utf-8")
        (inbox / "b.md").write_text("from: @system\n\nupgrade\n", encoding="utf-8")
        b = observer_data.Backend(self.home)
        r1 = b.inbox_action("workerA1", "a.md", "delete")
        self.assertTrue(r1["ok"])
        self.assertFalse((inbox / "a.md").exists())
        self.assertFalse((inbox / "read" / "a.md").exists())
        r2 = b.inbox_action("workerA1", "b.md", "read")
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["archived_as"], "b.md")
        self.assertFalse((inbox / "b.md").exists())
        self.assertEqual((inbox / "read" / "b.md").read_text(encoding="utf-8"),
                         "from: @system\n\nupgrade\n")

    def test_mark_read_avoids_overwrite(self):
        inbox = self.worker / "inbox"
        (inbox / "read").mkdir(parents=True, exist_ok=True)
        (inbox / "read" / "UPGRADE.md").write_text("old", encoding="utf-8")
        (inbox / "UPGRADE.md").write_text("new", encoding="utf-8")
        r = observer_data.Backend(self.home).inbox_action("workerA1", "UPGRADE.md", "read")
        self.assertTrue(r["ok"])
        self.assertEqual(r["archived_as"], "UPGRADE-2.md")
        self.assertEqual((inbox / "read" / "UPGRADE.md").read_text(encoding="utf-8"), "old")
        self.assertEqual((inbox / "read" / "UPGRADE-2.md").read_text(encoding="utf-8"), "new")

    def test_validation_and_missing(self):
        b = observer_data.Backend(self.home)
        with self.assertRaises(ValueError):
            b.inbox_action("workerA1", "a.md", "archive")
        with self.assertRaises(ValueError):
            b.inbox_action("workerA1", "../a.md", "delete")
        with self.assertRaises(ValueError):
            b.inbox_action("workerA1", ".secret", "delete")
        with self.assertRaises(observer_data.NotFound):
            b.inbox_action("workerA1", "missing.md", "read")

    def test_http_inbox_action(self):
        inbox = self.worker / "inbox"
        (inbox / "m1.md").write_text("hi", encoding="utf-8")
        (inbox / "m2.md").write_text("bye", encoding="utf-8")
        srv = observer_http.serve(self.home, port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base = f"http://127.0.0.1:{srv.server_port}"

        def post(path, body):
            req = urllib.request.Request(
                base + path, data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        code, data = post("/api/instance/workerA1/inbox/action", {"name": "m1.md", "action": "read"})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue((inbox / "read" / "m1.md").is_file())

        code, data = post("/api/instance/workerA1/inbox/action", {"name": "m2.md", "action": "delete"})
        self.assertEqual(code, 200)
        self.assertFalse((inbox / "m2.md").exists())

        code, _ = post("/api/instance/workerA1/inbox/action", {"name": "m2.md", "action": "delete"})
        self.assertEqual(code, 404)
        code, _ = post("/api/instance/workerA1/inbox/action", {"name": "../x", "action": "delete"})
        self.assertEqual(code, 400)


class SwitchConfigTest(Base):
    """Quick config switching from the button under the input box."""

    def setUp(self):
        super().setUp()
        (self.home / "config.toml").write_text(
            '[config1]\nadapter = "pi"\n\n'
            '[config-codex]\nadapter = "codex"\n\n'
            '[config-plain]\nmodel = "x"\n',
            encoding="utf-8")
        (self.worker / "local" / "config").write_text("config1\n", encoding="utf-8")
        (self.worker / "local" / "adapter").write_text("pi\n", encoding="utf-8")

    def test_switch_args_and_cache_refresh(self):
        _write_stub(self.home / "recruit.py", 
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "target = pathlib.Path(args[args.index('--switch') + 1])\n"
            "inst = target / '.aaio' if (target / '.aaio').is_dir() else target\n"
            "cfg = args[args.index('--config') + 1]\n"
            "(inst / 'local' / 'config').write_text(cfg + '\\n', encoding='utf-8')\n"
            "if '--adapter' in args:\n"
            "    h = args[args.index('--adapter') + 1]\n"
            "    (inst / 'local' / 'adapter').write_text(h + '\\n', encoding='utf-8')\n"
            "print(json.dumps(args))\n",
            encoding="utf-8")
        b = observer_data.Backend(self.home)
        before = {i["name"]: i for i in b.tree()["instances"]}["workerA1"]
        self.assertEqual((before["provider"], before["adapter"]), ("config1", "pi"))

        r = b.switch_config("workerA1", "config-codex")
        self.assertTrue(r["ok"])
        args = json.loads(r["output"])
        self.assertEqual(args[0], "--switch")
        self.assertEqual(args[args.index("--config") + 1], "config-codex")
        self.assertEqual(args[args.index("--adapter") + 1], "codex")
        after = {i["name"]: i for i in b.tree()["instances"]}["workerA1"]
        self.assertEqual((after["provider"], after["adapter"]), ("config-codex", "codex"))

        r2 = b.switch_config("workerA1", "config-plain")
        self.assertTrue(r2["ok"])
        args2 = json.loads(r2["output"])
        self.assertNotIn("--adapter", args2)
        self.assertEqual(args2[args2.index("--config") + 1], "config-plain")

    def test_switch_failure_preserves_config(self):
        _write_stub(self.home / "recruit.py", 
            "import sys\nprint('switch failed: running, nothing changed (switch after this turn ends)', file=sys.stderr)\nsys.exit(1)\n",
            encoding="utf-8")
        b = observer_data.Backend(self.home)
        r = b.switch_config("workerA1", "config-codex")
        self.assertFalse(r["ok"])
        self.assertIn("running", r["error"])
        self.assertEqual((self.worker / "local" / "config").read_text(encoding="utf-8").strip(), "config1")

    def test_switch_validation_and_http(self):
        _write_stub(self.home / "recruit.py", "print('ok')\n", encoding="utf-8")
        srv = observer_http.serve(self.home, port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base = f"http://127.0.0.1:{srv.server_port}"

        def post(path, body):
            req = urllib.request.Request(
                base + path, data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        code, data = post("/api/instance/workerA1/switch", {"config": "config-codex"})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

        code, data = post("/api/instance/workerA1/switch", {"config": "config-nope"})
        self.assertEqual(code, 200)
        self.assertFalse(data["ok"])
        self.assertIn("config.toml", data["error"])

        code, _ = post("/api/instance/workerA1/switch", {"config": "--bad"})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
