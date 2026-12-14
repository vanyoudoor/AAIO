#!/usr/bin/env python3
"""test_namespace_view.py: inside a PID namespace an instance must still see right and be able to stop. Needs 3.11+.

Scripts in an instance cannot see processes outside, so:
  · "is a turn running" asks `get_lock.py` (whether the concurrency lock is held); probing locks happens only there, and booked ones are not probed again;
  · "is watch running" checks whether anyone listens on its pipe;
  · inside an instance `ops.py stop` passes word through the pipe, watch acts from outside, and the reply is left in the instance.
"""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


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


G = load("get_lock_d136", REPO / "instance" / "get_lock.py")
R = load("roster_d136", REPO / "instance" / "runtime" / "roster.py")
W = load("watch_d136", REPO / "instance" / "watch.py")
OPS = load("ops_d136", REPO / "instance" / "runtime" / "ops.py")
RECRUIT = load("recruit_d136", REPO / "instance" / "recruit.py")
STEP = load("drv_d136", REPO / "instance" / "runtime" / "run.py")
SLOTS = 3


def table(scan: bool, entries: list) -> str:
    out = [f"scan = {'true' if scan else 'false'}\n\n"]
    for name, path in entries:
        out.append(f'[[instance]]\nname = "{name}"\npath = "{path}"\ndescription = ""\n\n')
    return "".join(out)


class Base(unittest.TestCase):
    """Global dir (3 locks, the lock script) + a top-level manager (boss) + its worker (w1); instances carry roster and ops."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="d136-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        (self.home / "slots").mkdir(parents=True)
        for i in range(SLOTS):
            (self.home / "slots" / f"{i}.lock").touch()
        for name in ("get_lock.py",):
            shutil.copy2(REPO / "instance" / name, self.home / name)
        self.boss = self.make("boss", self.home)
        self.w1 = self.make("w1", self.boss)
        (self.home / "registry.toml").write_text(table(True, [("boss", self.boss)]), encoding="utf-8")
        (self.boss / "registry.toml").write_text(table(True, [("w1", self.w1)]), encoding="utf-8")
        self._held = []
        self.addCleanup(lambda: [f.close() for f in self._held])
        R._HOLDERS.clear()

    def make(self, folder, upper) -> Path:
        inst = self.tmp / folder / ".aaio"
        (inst / "local").mkdir(parents=True)
        (inst / "inbox").mkdir()
        (inst / "local" / "home").write_text(str(self.home), encoding="utf-8")
        (inst / "local" / "manager").write_text(str(upper), encoding="utf-8")
        for name in ("roster.py", "ops.py"):
            shutil.copy2(REPO / "instance" / "runtime" / name, inst / name)
        return inst

    def occupy(self, inst: Path, flock: bool = True) -> Path:
        """Ask for a lock the way ③ does (booked), then really hold it."""
        pick, why = G.Locks(self.home).grant(inst, G.group_of(inst))
        self.assertIsNotNone(pick, why)
        if flock:
            f = open(pick, "a+")
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._held.append(f)
        return pick

    def fake_run(self, inst: Path) -> subprocess.Popen:
        """Fake "this instance is running": a process with the instance path on its command line, pid recorded in `local/run.pid`."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(inst)],
                                start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        (inst / "local" / "run.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        return proc

    def listen(self) -> None:
        """Start watch's listening thread in this process (the same two functions real watch uses)."""
        fd = W.open_fifo(self.home)
        self.assertIsNotNone(fd)
        if sys.platform.startswith("linux"):
            self.addCleanup(os.close, fd)
        # macOS: close() while another thread is in read() on this FIFO hangs forever (the process cannot even be SIGKILLed),
        # so it is not closed there and is left for the test process's exit. Real watch never closes it, so it is unaffected.
        threading.Thread(target=W.listen, args=(self.home / "registry.toml", fd), daemon=True).start()


class WhoHoldsALock(Base):
    def test_ledger_remembers_the_instance(self):
        pick = self.occupy(self.w1)
        rows = {row["lock"]: row for row in G.survey(self.home)}
        self.assertEqual(sum(1 for r in rows.values() if r["held"]), 1)
        self.assertEqual(rows[pick.name]["path"], str(self.w1))
        self.assertEqual(rows[pick.name]["instance"], "w1")
        self.assertEqual(rows[pick.name]["group"], "boss")

    def test_a_lock_on_the_ledger_is_never_probed_again(self):
        """A lock just granted that its holder has not taken yet: counts as held, and is **not probed** (probing would lock the holder out)."""
        pick = self.occupy(self.w1, flock=False)
        probed = []
        real = G.Locks._occupied

        def spy(self_, path):
            probed.append(Path(path).name)
            return real(self_, path)

        with mock.patch.object(G.Locks, "_occupied", spy):
            rows = {row["lock"]: row for row in G.survey(self.home)}
        self.assertTrue(rows[pick.name]["held"])
        self.assertNotIn(pick.name, probed)
        self.assertEqual(len(probed), SLOTS - 1)                 # only unbooked ones are probed

    def test_holder_gone_is_struck_off(self):
        pick = self.occupy(self.w1, flock=False)
        locks = G.Locks(self.home)
        state = locks._read_state()
        locks._write_state({k: (v[0], v[1] - 60, v[2]) for k, v in state.items()})   # granted long ago, nobody holds it
        self.assertFalse({r["lock"]: r for r in G.survey(self.home)}[pick.name]["held"])

    def test_old_ledger_lines_still_read(self):
        (self.home / "locks.state").write_text(f"0.lock\tboss\t{time.time():.3f}\n", encoding="utf-8")
        self.assertEqual(G.Locks(self.home)._read_state()["0.lock"][2], "")

    def test_snapshot_json(self):
        self.occupy(self.w1)
        r = subprocess.run([sys.executable, str(self.home / "get_lock.py"), "--snapshot", "--json", str(self.home)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual([row["path"] for row in data["slots"] if row["held"]], [str(self.w1)])


class RosterAsksTheLock(Base):
    def test_running_means_holding_a_lock(self):
        self.assertFalse(R.really_running(self.w1))
        R._HOLDERS.clear()
        self.occupy(self.w1)
        self.assertTrue(R.really_running(self.w1))               # recognized without run.pid too: processes are not looked at
        self.assertFalse(R.really_running(self.boss))

    def test_a_visible_process_without_a_lock_is_not_a_round(self):
        self.fake_run(self.w1)
        self.assertFalse(R.really_running(self.w1))

    def test_falls_back_to_the_pid_when_nobody_hands_out_locks(self):
        (self.home / "get_lock.py").unlink()
        self.fake_run(self.w1)
        self.assertTrue(R.really_running(self.w1))

    def test_watch_is_the_pipe_being_listened_to(self):
        self.assertFalse(R.watch_of(self.home)["running"])       # no pipe and no pid
        self.listen()
        self.assertTrue(R.watch_of(self.home)["running"])

    def test_pipe_with_nobody_listening(self):
        os.mkfifo(self.home / "watch.fifo")
        (self.home / "watch.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        self.assertFalse(R.watch_of(self.home)["running"])

    def test_no_pipe_falls_back_to_the_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "watch.py"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        (self.home / "watch.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        deadline = time.time() + 10                      # wait for the child's exec: before that its cmdline is still the parent's
        while "watch.py" not in R.cmdline_of(proc.pid) and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(R.watch_of(self.home)["running"])


class FromInsideTheNamespace(Base):
    """The whole path run inside a real namespace: exactly the scenario the test manager got wrong back then."""

    def roster_inside(self, inst: Path) -> dict:
        prefix = STEP.namespace_prefix()
        if not prefix:
            self.skipTest("this machine cannot create PID namespaces (unprivileged user namespaces off?)")
        r = subprocess.run(prefix + [sys.executable, str(inst / "roster.py"), "--json"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_roster_sees_watch_and_the_running_peer(self):
        self.listen()
        self.fake_run(self.w1)
        self.occupy(self.w1)
        (self.w1 / "local" / "status.json").write_text(
            json.dumps({"state": "request", "ts": time.time()}), encoding="utf-8")
        data = self.roster_inside(self.boss)
        self.assertTrue(data["wake"]["watch"]["running"], "watch must be seen running from inside a namespace too")
        states = {row["name"]: row["state"] for row in data["entries"]}
        self.assertEqual(states["w1"], "request", "a peer that really runs must not show as interrupted")

    def test_roster_still_catches_a_dead_round(self):
        (self.w1 / "local" / "status.json").write_text(
            json.dumps({"state": "request", "ts": time.time()}), encoding="utf-8")
        data = self.roster_inside(self.boss)
        self.assertFalse(data["wake"]["watch"]["running"])
        self.assertEqual({row["name"]: row["state"] for row in data["entries"]}["w1"], "interrupted")


class StopThroughWatch(Base):
    def relay(self, inst: Path) -> dict:
        with mock.patch.dict(os.environ, {OPS.IN_NAMESPACE_ENV: "1"}), \
                mock.patch.object(OPS, "RELAY_WAIT", 20.0), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return OPS.do_stop(inst)

    def test_watch_does_the_killing(self):
        self.listen()
        proc = self.fake_run(self.w1)
        (self.w1 / "inbox" / "0001.md").write_text("to: w1\n\none\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            result = self.relay(self.w1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["killed"], 1)
        proc.wait(timeout=10)                                    # really killed
        status = json.loads((self.w1 / "local" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "stopped")
        self.assertFalse((self.w1 / "local" / "stop.reply").exists())    # reply collected

    def test_not_running_is_said_plainly(self):
        self.listen()
        result = self.relay(self.w1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["killed"], 0)

    def test_without_watch_it_cannot_stop_anyone(self):
        proc = self.fake_run(self.w1)
        result = self.relay(self.w1)
        self.assertFalse(result["ok"])
        self.assertIn("watch is not running", result["error"])
        self.assertIsNone(proc.poll())                           # left alone

    def test_cli_exits_nonzero_when_it_could_not_stop(self):
        env = dict(os.environ, **{OPS.IN_NAMESPACE_ENV: "1"})
        r = subprocess.run([sys.executable, str(self.boss / "ops.py"), "stop", "w1"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("watch is not running", r.stderr)

    def test_strangers_are_ignored(self):
        """Anyone can write to the pipe: act only on instances registered in the tree."""
        stray = self.make("stray", self.home)                    # not registered
        proc = self.fake_run(stray)
        with contextlib.redirect_stdout(io.StringIO()):
            W.handle_request(self.home / "registry.toml", f"stop\t{stray}\tabcd")
            W.handle_request(self.home / "registry.toml", f"stop\t{self.w1}\t../../x")   # invalid reply id
            W.handle_request(self.home / "registry.toml", "some random line")
        self.assertIsNone(proc.poll())
        self.assertFalse((stray / "local" / "stop.reply").exists())
        self.assertFalse((self.w1 / "local" / "stop.reply").exists())


class RemoveAsksTheLock(Base):
    def test_refuses_a_round_it_cannot_see(self):
        """Removing a worker from inside an instance: its process is invisible, but it holds a lock, so it is still not removed."""
        self.occupy(self.w1)
        with self.assertRaises(SystemExit) as caught:
            RECRUIT.remove_instance(self.w1.parent, self.home)
        self.assertIn("running a turn", str(caught.exception))

    def test_cli_exits_nonzero_when_refused(self):
        (self.w1 / "inbox" / "0001.md").write_text("to: w1\n\none\n", encoding="utf-8")
        r = subprocess.run([sys.executable, str(REPO / "instance" / "recruit.py"), "--remove",
                            str(self.w1.parent), "--home", str(self.home)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("did not remove", r.stderr)


if __name__ == "__main__":
    unittest.main()
