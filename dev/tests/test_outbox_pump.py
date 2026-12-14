#!/usr/bin/env python3
"""test_outbox_pump.py: live delivery: while the adapter runs, a thread of ③ looks at outbox every few seconds,
delivering finished new messages at once; just-written ones are left alone; undeliverable ones do not call deliver.py again and again.

Needs Python 3.11+ (`tomllib`): `python3.11 -m unittest discover -s tests`.
"""
import importlib.util
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path


def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)


def load_step():
    spec = importlib.util.spec_from_file_location("driver_under_test_pump", REPO / "instance" / "runtime" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STEP = load_step()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def entry(name: str, path: Path) -> str:
    return f'[[instance]]\nname = "{name}"\npath = "{path}"\ndescription = ""\n\n'


class Pump(unittest.TestCase):
    """Tree: boss in the root table, a and b in boss's table; a is running a turn and its outbox is delivered by the pump."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.boss = self.tmp / "boss" / ".aaio"
        self.a = self.tmp / "a" / ".aaio"
        self.b = self.tmp / "b" / ".aaio"
        for inst in (self.boss, self.a, self.b):
            write(inst / "IDENTITY.md", "identity\n")
            for d in ("inbox", "outbox", "sent", "local"):
                (inst / d).mkdir(parents=True, exist_ok=True)
        write(self.home / "registry.toml", entry("boss", self.boss))
        write(self.boss / "registry.toml", entry("a", self.a) + entry("b", self.b))
        write(self.boss / "local" / "manager", f"{self.home}\n")
        for inst in (self.a, self.b):
            write(inst / "local" / "home", f"{self.home}\n")
            write(inst / "local" / "manager", f"{self.boss}\n")
        write(self.a / "local" / "budget", "5\n")
        write(self.a / "local" / "budget-sent", "0\n")
        os.environ["AAIO_TEST_NO_POKE"] = "1"
        self.addCleanup(os.environ.pop, "AAIO_TEST_NO_POKE", None)
        # Shortened times: look every 0.05 s, stable 0.3 s after writing, fallback 1 s
        for name, value in (("PUMP_POLL_SECONDS", 0.05), ("PUMP_SETTLE_SECONDS", 0.3),
                            ("PUMP_RETRY_SECONDS", 1.0)):
            old = getattr(STEP, name)
            setattr(STEP, name, value)
            self.addCleanup(setattr, STEP, name, old)
        self.calls = 0
        real = STEP.deliver_outbox

        def counted(inst, min_age=0):
            self.calls += 1
            return real(inst, min_age)
        STEP.deliver_outbox = counted
        self.addCleanup(setattr, STEP, "deliver_outbox", real)
        self.pump = STEP.OutboxPump(self.a)
        self.pump.start()
        self.addCleanup(self.pump.stop)

    def inbox(self, inst: Path) -> list:
        return sorted(p.name for p in (inst / "inbox").iterdir() if p.is_file())

    def wait_for(self, cond, seconds: float = 10) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.05)
        return False

    def test_delivers_while_the_round_runs(self):
        write(self.a / "outbox" / "q.md", "to: b\ntype: question\n\na question midway\n")
        self.assertTrue(self.wait_for(lambda: self.inbox(self.b)), "a message written mid-turn should be delivered at once")
        self.assertFalse((self.a / "outbox" / "q.md").exists())
        (name,) = self.inbox(self.b)
        self.assertIn("budget: 4", (self.b / "inbox" / name).read_text(encoding="utf-8"))
        write(self.a / "outbox" / "r.md", "to: boss\n\nsecond one\n")
        self.assertTrue(self.wait_for(lambda: self.inbox(self.boss)))
        (name,) = self.inbox(self.boss)
        self.assertIn("budget: 3", (self.boss / "inbox" / name).read_text(encoding="utf-8"))   # the 2nd of the whole turn

    def test_a_file_still_being_written_waits(self):
        path = self.a / "outbox" / "long.md"
        write(path, "to: b\n\npart 1\n")
        for i in range(6):                  # changed every 0.1 s, never 0.3 s stable
            time.sleep(0.1)
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"part {i + 2}\n")
        self.assertEqual(self.inbox(self.b), [], "a file still being written must not be delivered")
        self.assertTrue(self.wait_for(lambda: self.inbox(self.b)))
        (name,) = self.inbox(self.b)
        self.assertIn("part 7", (self.b / "inbox" / name).read_text(encoding="utf-8"))  # what is delivered is the finished full text

    def test_undeliverable_does_not_spin(self):
        write(self.a / "outbox" / "x.md", "to: no-such-one\n\nbody\n")
        self.assertTrue(self.wait_for(lambda: (self.a / "inbox" / "ERROR.md").exists()))
        n = self.calls
        time.sleep(0.6)                     # before the fallback (1 s): no new call if the file did not change
        self.assertEqual(self.calls, n)
        self.assertTrue(self.wait_for(lambda: self.calls > n, 3), "try once more when the fallback time is up")
        text = (self.a / "inbox" / "ERROR.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("no-such-one"), 1, "the same file is reported only once")

    def test_empty_outbox_never_calls_deliver(self):
        time.sleep(0.5)
        self.assertEqual(self.calls, 0)

    def test_stop_is_prompt(self):
        t = time.time()
        self.pump.stop()
        self.assertLess(time.time() - t, 1)
        self.assertFalse(self.pump.is_alive())


if __name__ == "__main__":
    unittest.main()
