"""watch.py's single-process whole-tree waking: recursive discovery, per-group switches, status reporting existence.

No resident process is started: the pure functions `discover` / `scan_once` / `tree_report` / `entry_problems` are tested directly,
plus `registry.py`'s `scan on|off` and `add --role`. The part that really starts processes (`--wake` / `--stop`) is left to manual testing.
"""
import json
import io
import contextlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import os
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

import watch  # noqa: E402

RUN_STUB = ("import pathlib, sys\n"
            "pathlib.Path(sys.argv[1], 'poked').write_text('ok', encoding='utf-8')\n")


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def table(scan: bool, entries: list) -> str:
    out = [f"scan = {'true' if scan else 'false'}\n\n"]
    for name, path, role in entries:
        out.append(f'[[instance]]\nname = "{name}"\npath = "{path}"\n'
                   f'role = "{role}"\ndescription = ""\n\n')
    return "".join(out)


class Base(unittest.TestCase):
    """A temp tree root: boss (manager) in the home table (on), a (worker) in boss's table (off)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="watch-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.boss = self._inst("boss")
        self.a = self._inst("a")

    def _inst(self, name: str) -> Path:
        inst = self.tmp / name / ".aaio"
        (inst / "local").mkdir(parents=True, exist_ok=True)
        (inst / "inbox").mkdir(exist_ok=True)
        (inst / "IDENTITY.md").write_text(name, encoding="utf-8")
        return inst

    def stub(self, inst: Path) -> None:
        write(inst / "runtime" / "run.py", RUN_STUB)

    def wait(self, path: Path, timeout: float = 8.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if path.exists():
                return True
            time.sleep(0.05)
        return False

    @property
    def root(self) -> Path:
        return self.home / "registry.toml"


class Recurse(Base):
    def setUp(self):
        super().setUp()
        write(self.root, table(True, [("boss", self.boss, "manager")]))
        write(self.boss / "registry.toml", table(False, [("a", self.a, "worker")]))

    def test_walks_tree_even_when_group_is_off(self):
        rows = watch.discover(self.root)
        self.assertEqual([r["table"] for r in rows],
                         [self.root, self.boss / "registry.toml"], "discovery goes down even when the switch is off")
        self.assertTrue(rows[0]["scan"])
        self.assertFalse(rows[1]["scan"], "group tables are off by default")

    def test_scan_only_open_tables(self):
        self.stub(self.boss)
        self.stub(self.a)
        watch.scan_once(self.root, [])
        self.assertTrue(self.wait(self.boss / "poked"), "a table that is on should start its instances")
        self.assertFalse((self.a / "poked").exists(), "instances of a group that is off must not be started at all")

    def test_turning_group_on_starts_it(self):
        write(self.boss / "registry.toml", table(True, [("a", self.a, "worker")]))
        self.stub(self.a)
        watch.scan_once(self.root, [])
        self.assertTrue(self.wait(self.a / "poked"), "turning the switch on should start it")

    def test_closed_root_starts_nothing(self):
        write(self.root, table(False, [("boss", self.boss, "manager")]))
        self.stub(self.boss)
        watch.scan_once(self.root, [])
        time.sleep(0.5)
        self.assertFalse((self.boss / "poked").exists(), "the root table also follows its own switch")


class Reports(Base):
    def test_manager_without_table(self):
        problems = watch.entry_problems({"name": "boss", "path": str(self.boss), "role": "manager"})
        self.assertTrue(any("manager" in p for p in problems), problems)

    def test_worker_without_table_is_fine(self):
        self.assertEqual(watch.entry_problems(
            {"name": "a", "path": str(self.a), "role": "worker"}), [])

    def test_missing_dir(self):
        problems = watch.entry_problems(
            {"name": "x", "path": str(self.tmp / "gone"), "role": "worker"})
        self.assertTrue(any("is gone" in p for p in problems), problems)

    def test_broken_table_shows_up(self):
        write(self.root, "scan = true\n\n[[instance]\nname = \"x\"\n")   # broken TOML
        lines, _ = watch.tree_report(self.root)
        self.assertTrue(any("unreadable" in line for line in lines), lines)

    def test_status_without_process_returns_one(self):
        write(self.root, table(True, [("boss", self.boss, "manager")]))
        self.assertEqual(watch.status(self.root), 1)
        self.assertEqual(watch.wake(self.root), 1, "cannot nudge it when not running")


class RegistrySwitch(Base):
    def call(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(REPO / "instance" / "registry.py"), *args],
                              capture_output=True, text=True)

    def test_scan_on_off(self):
        write(self.root, table(False, []))
        out = self.call(str(self.root), "scan", "on")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("scan = true", self.root.read_text(encoding="utf-8"))
        self.call(str(self.root), "scan", "off")
        self.assertIn("scan = false", self.root.read_text(encoding="utf-8"))

    def test_scan_toggle_keeps_entries(self):
        write(self.root, table(False, [("boss", self.boss, "manager")]))
        self.call(str(self.root), "scan", "on")
        entries, scan, _ = watch.load_table(self.root)
        self.assertTrue(scan)
        self.assertEqual([e["name"] for e in entries], ["boss"], "the switch must not touch entries")

    def test_add_records_role(self):
        write(self.root, table(True, []))
        out = self.call(str(self.root), "add", "a", str(self.a), "", "--role", "worker")
        self.assertEqual(out.returncode, 0, out.stderr)
        entries, _, _ = watch.load_table(self.root)
        self.assertEqual(entries[0]["role"], "worker")
        self.assertTrue(self.root.read_text(encoding="utf-8").startswith("scan = true"),
                        "the switch must stay at the top of the file (a TOML top-level key)")


class StopAll(Base):
    """`--stop-all`: stop watch + interrupt the running turns in the tree one by one (each instance's own `ops.py stop`)."""

    def setUp(self):
        super().setUp()
        write(self.home / "registry.toml", table(True, [("boss", self.boss, "manager")]))
        write(self.boss / "registry.toml", table(False, [("a", self.a, "worker")]))   # stop even when the group switch is off
        for inst, upper in ((self.boss, self.home), (self.a, self.boss)):
            write(inst / "local" / "home", str(self.home))
            write(inst / "local" / "manager", str(upper))
            for name in ("ops.py", "roster.py"):
                shutil.copy2(REPO / "instance" / "runtime" / name, inst / name)

    def run_fake(self, inst: Path):
        """Fake "this instance is running": a process with the instance path on its command line, pid recorded in `local/run.pid`."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(inst)],
                                start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        write(inst / "local" / "run.pid", f"{proc.pid}\n")
        deadline = time.time() + 5          # right after fork the cmdline may still be the parent's: wait until it shows
        while watch.running_pids(inst) != [proc.pid] and time.time() < deadline:
            time.sleep(0.05)
        return proc

    def stop_all(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = watch.stop_all(self.home / "registry.toml")
        return code, out.getvalue()

    def test_nothing_running(self):
        code, text = self.stop_all()
        self.assertEqual(code, 0, text)
        self.assertIn("No instance in the tree is running", text)
        self.assertFalse((self.boss / "local" / "status.json").exists())    # ones not running are not touched

    def test_stops_the_running_ones_only(self):
        proc = self.run_fake(self.a)
        write(self.a / "inbox" / "0001.md", "to: a\n\none\n")
        self.assertEqual(watch.running_pids(self.a), [proc.pid])
        code, text = self.stop_all()
        self.assertEqual(code, 0, text)
        self.assertIn("Interrupted 1 running", text)
        self.assertIn("a", text)
        proc.wait(timeout=10)                                                # really killed
        self.assertEqual(watch.running_pids(self.a), [])
        status = json.loads((self.a / "local" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "stopped")
        self.assertFalse((self.boss / "local" / "status.json").exists())    # boss, not running, untouched

    def test_missing_ops_is_reported(self):
        self.run_fake(self.a)
        (self.a / "ops.py").unlink()
        code, text = self.stop_all()
        self.assertEqual(code, 1, text)
        self.assertIn("not stopped: a", text)


class DefaultRootTable(Base):
    """Without `<root table>`, look in the global dir; error only if not found."""

    def test_omitted_table_falls_back_to_global_registry(self):
        self.assertEqual(watch.root_table([]), watch.DEFAULT_HOME / watch.REGISTRY)

    def test_given_table_is_used(self):
        self.assertEqual(watch.root_table([str(self.root)]), self.root.resolve())

    def test_missing_default_table_errors(self):
        with mock.patch.object(watch, "DEFAULT_HOME", self.tmp / "nope"):
            with self.assertRaises(SystemExit) as cm:
                watch.main(["watch.py", "--status"])
            self.assertEqual(cm.exception.code, 2)

    def test_missing_given_table_errors(self):
        with self.assertRaises(SystemExit) as cm:
            watch.main(["watch.py", str(self.tmp / "nope" / "registry.toml"), "--status"])
        self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
