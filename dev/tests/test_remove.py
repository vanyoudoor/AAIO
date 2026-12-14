#!/usr/bin/env python3
"""test_remove.py: `recruit.py --remove`: deletes only the registration, touches no files; refuses when something would be lost (unless --force). Needs 3.11+."""
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RECRUIT = load("recruit_under_test", REPO / "instance" / "recruit.py")


class Remove(unittest.TestCase):
    """Global dir + a top-level manager (boss) + its worker (w1)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir(parents=True)
        self.global_table = self.home / "registry.toml"
        self.global_table.write_text("# table\n", encoding="utf-8")
        self.boss = self.make("boss", self.home, self.global_table, "boss")
        self.boss_table = self.boss / "registry.toml"
        self.boss_table.write_text("# table\n", encoding="utf-8")
        self.w1 = self.make("w1", self.boss, self.boss_table, "w1")

    def make(self, folder, upper, table, name):
        inst = self.tmp / folder / ".aaio"
        (inst / "local").mkdir(parents=True)
        (inst / "local" / "home").write_text(str(self.home), encoding="utf-8")
        (inst / "local" / "manager").write_text(str(upper), encoding="utf-8")
        self.add_entry(table, name, inst)
        return inst

    def add_entry(self, table, name, inst):
        text = table.read_text(encoding="utf-8") if table.exists() else "# table\n"
        table.write_text(text + f'[[instance]]\nname = "{name}"\npath = "{inst.resolve()}"\n'
                               f'description = ""\n\n', encoding="utf-8")

    def names(self, table):
        return [e.get("name") for e in RECRUIT.read_entries(table)]

    # ── tests ──

    def test_refuses_when_there_is_unfinished_business(self):
        """Something still in inbox / outbox, or still running: refuse and say what."""
        for box, name in (("inbox", "0001.md"), ("outbox", "reply.md")):
            (self.w1 / box).mkdir(parents=True, exist_ok=True)
            (self.w1 / box / name).write_text("hello\n", encoding="utf-8")
        (self.w1 / "inbox" / "read").mkdir()
        (self.w1 / "inbox" / "read" / "old.md").write_text("handled ones do not count\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            RECRUIT.remove_instance(self.w1.parent, self.home)
        text = str(caught.exception)
        self.assertIn("1 unprocessed in inbox", text)
        self.assertIn("1 unsent in outbox", text)
        self.assertIn("--force", text)
        self.assertIn("w1", self.names(self.boss_table))             # registration still there

    def test_refuses_while_running(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(self.w1)])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        (self.w1 / "local" / "run.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            RECRUIT.remove_instance(self.w1.parent, self.home)
        self.assertIn("running a turn", str(caught.exception))
        self.assertIn("w1", self.names(self.boss_table))

    def test_clean_instance_needs_no_force(self):
        (self.w1 / "inbox" / "read").mkdir(parents=True)
        (self.w1 / "inbox" / "read" / "old.md").write_text("handled\n", encoding="utf-8")
        self.assertEqual(RECRUIT.remove_instance(self.w1.parent, self.home), 0)
        self.assertNotIn("w1", self.names(self.boss_table))

    def test_removes_the_entry_keeps_every_file(self):
        (self.w1 / "inbox" / "0001.md").parent.mkdir(parents=True, exist_ok=True)
        (self.w1 / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
        self.assertEqual(RECRUIT.remove_instance(self.w1.parent, self.home, force=True), 0)   # unread ones: needs --force
        self.assertNotIn("w1", self.names(self.boss_table))          # registration gone
        self.assertTrue(self.w1.is_dir())                            # dir still there
        self.assertTrue((self.w1 / "inbox" / "0001.md").is_file())   # message still there
        self.assertTrue((self.w1 / "local" / "manager").is_file())   # pointer untouched too

    def test_top_manager_goes_out_of_the_global_table(self):
        RECRUIT.remove_instance(self.boss.parent, self.home)
        self.assertNotIn("boss", self.names(self.global_table))
        self.assertTrue(self.boss.is_dir())

    def test_keeps_the_managers_own_table(self):
        RECRUIT.remove_instance(self.boss.parent, self.home)
        self.assertTrue(self.boss_table.is_file())
        self.assertIn("w1", self.names(self.boss_table))             # the worker's table not changed at all

    def test_other_entries_untouched(self):
        other = self.make("w2", self.boss, self.boss_table, "w2")
        RECRUIT.remove_instance(self.w1.parent, self.home)
        self.assertEqual(self.names(self.boss_table), ["w2"])
        self.assertTrue(other.is_dir())

    def test_not_registered_complains(self):
        RECRUIT.remove_instance(self.w1.parent, self.home)
        with self.assertRaises(SystemExit):
            RECRUIT.remove_instance(self.w1.parent, self.home)       # already removed

    def test_no_pointer_complains(self):
        stray = self.tmp / "stray" / ".aaio"
        (stray / "local").mkdir(parents=True)
        with self.assertRaises(SystemExit):
            RECRUIT.remove_instance(stray.parent, self.home)


if __name__ == "__main__":
    unittest.main()
