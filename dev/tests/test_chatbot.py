#!/usr/bin/env python3
"""test_chatbot.py: the chatbot role: wake text = the messages' original text merged into one (headers stripped, with times, attachment lines),
system-written ones not sent, switching conversations by TTL like ordinary instances; recruit can build at top level or under a manager; the roster recognizes it. Needs 3.11+.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


def _repo_root(start: Path) -> Path:
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STEP = load("driver_under_test_cb", REPO / "instance" / "runtime" / "run.py")


class ChatText(unittest.TestCase):
    def setUp(self):
        self.inst = Path(tempfile.mkdtemp(prefix="chatbot-"))
        self.addCleanup(shutil.rmtree, self.inst, True)
        (self.inst / "inbox").mkdir()
        (self.inst / "local").mkdir()
        (self.inst / "local" / "role").write_text("chatbot\n", encoding="utf-8")

    def msg(self, name: str, text: str, when: float) -> Path:
        path = self.inst / "inbox" / name
        path.write_text(text, encoding="utf-8")
        os.utime(path, (when, when))
        return path

    def test_heads_go_time_and_attachments_stay(self):
        t1 = time.mktime((2026, 11, 16, 8, 14, 0, 0, 0, -1))
        a = self.msg("1.md", "to: c\nfrom: @user\nbudget: 6\nattach: /x/a b.png\n\n  look at this picture\nsecond line\n", t1)
        b = self.msg("2.md", "to: c\nfrom: boss\nbudget: 0\ntype: note\n\nFYI: shutting down tonight\n", t1 + 60)
        self.assertEqual(STEP.chat_text([a, b]),
                         "[2026-11-16 08:14]\nlook at this picture\nsecond line\nAttachment: /x/a b.png\n\n[2026-11-16 08:15]\nFYI: shutting down tonight")

    def test_only_attachment(self):
        t = time.mktime((2026, 11, 16, 9, 0, 0, 0, 0, -1))
        a = self.msg("1.md", "from: @user\nattach: /x/a.png\n\n", t)
        self.assertEqual(STEP.chat_text([a]), "[2026-11-16 09:00]\nAttachment: /x/a.png")

    def test_system_files_are_not_sent_and_do_not_wake(self):
        now = time.time()
        self.msg("ERROR.md", "from: @system\nbudget: 1\n\n# something failed\n", now)
        self.msg("UPGRADE.md", "from: @system\nbudget: 0\n\nupgraded\n", now)
        self.assertEqual(STEP.wake_files(self.inst), [], "system-written messages do not wake a chatbot")
        self.assertEqual(STEP.chat_files(self.inst), [])
        self.msg("1.md", "from: @user\nbudget: 6\n\nhello\n", now)
        self.msg("2.md", "from: boss\nbudget: 0\n\nFYI\n", now)
        self.assertEqual(STEP.wake_files(self.inst), ["1.md"])
        self.assertEqual([p.name for p in STEP.chat_files(self.inst)], ["1.md", "2.md"], "FYI messages go along")

    def test_normal_instances_unchanged(self):
        (self.inst / "local" / "role").unlink()
        self.msg("ERROR.md", "from: @system\nbudget: 1\n\n# something failed\n", time.time())
        self.assertEqual(STEP.wake_files(self.inst), ["ERROR.md"])
        self.assertFalse(STEP.is_chatbot(self.inst))


class Ttl(unittest.TestCase):
    def test_chatbot_switches_after_ttl_too(self):
        inst = Path(tempfile.mkdtemp(prefix="chatbot-ttl-"))
        self.addCleanup(shutil.rmtree, inst, True)
        (inst / "local").mkdir()
        log = STEP.Log(inst)
        log.append("user_message", {"text": "hello", "files": []})
        log.conn.execute("UPDATE events SET ts=?", (int(time.time()) - 3 * 3600,))
        log.conn.commit()
        log = STEP.Log(inst)
        self.assertTrue(log.expired(), "ordinary instance: 3 hours without activity should switch")
        (inst / "local" / "role").write_text("chatbot\n", encoding="utf-8")
        self.assertTrue(log.expired(), "chatbot: likewise switches after 3 hours without activity")
        log.conn.execute("UPDATE events SET ts=?", (int(time.time()),))
        log.conn.commit()
        self.assertFalse(STEP.Log(inst).expired(), "chatbot: does not switch right after activity")


class Recruit(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="chatbot-recruit-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        env = dict(os.environ)
        env.pop("AAIO_IN_NAMESPACE", None)
        self.env = env
        self.run_ok([sys.executable, str(REPO / "instance" / "init.py"), "--home", str(self.home),
                     "--bin", str(self.root / "bin")])

    def run_ok(self, cmd):
        r = subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def recruit(self, path: Path, *extra):
        return self.run_ok([sys.executable, str(REPO / "instance" / "recruit.py"), str(path),
                            "--home", str(self.home), *extra])

    def test_top_level_and_under_a_manager(self):
        self.recruit(self.root / "boss")
        self.recruit(self.root / "c1", "--role", "chatbot")
        self.recruit(self.root / "c2", "--role", "chatbot", "--group", "boss")
        c1, c2 = self.root / "c1" / ".aaio", self.root / "c2" / ".aaio"
        for inst in (c1, c2):
            self.assertEqual((inst / "local" / "role").read_text().strip(), "chatbot")
            self.assertFalse((inst / "registry.toml").exists(), "a chatbot has no table of its own")
            self.assertIn("Role: chatbot", (inst / "IDENTITY.md").read_text(encoding="utf-8"))
        top = (self.home / "registry.toml").read_text(encoding="utf-8")
        boss = (self.root / "boss" / ".aaio" / "registry.toml").read_text(encoding="utf-8")
        self.assertIn('"c1"', top)
        self.assertIn('role = "chatbot"', top)
        self.assertIn('"c2"', boss)
        self.assertNotIn('"c2"', top)
        roster = load("roster_under_test_cb", REPO / "instance" / "runtime" / "roster.py")
        self.assertEqual(roster.role_of(c2), "chatbot")
        self.assertEqual(roster.role_of(self.root / "boss" / ".aaio"), "manager")

    def test_upgrade_rewrites_identity_without_a_notice(self):
        self.recruit(self.root / "c1", "--role", "chatbot")
        inst = self.root / "c1" / ".aaio"
        ident = inst / "IDENTITY.md"
        ident.write_text(ident.read_text(encoding="utf-8").replace("for people, not for the model", "old explanation"), encoding="utf-8")
        self.run_ok([sys.executable, str(REPO / "instance" / "recruit.py"), "--upgrade", str(self.root / "c1"),
                     "--home", str(self.home)])
        self.assertIn("for people, not for the model", ident.read_text(encoding="utf-8"), "the chatbot's identity explanation is replaced directly")
        self.assertFalse((inst / "IDENTITY.md.new").exists())
        self.assertFalse((inst / "inbox" / "UPGRADE.md").exists(), "no notice is put into a chatbot's inbox")


if __name__ == "__main__":
    unittest.main()
