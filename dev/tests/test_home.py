"""Choosing the global dir: `AAIO_HOME` → the repo root's `.aaio-home-path` pointer → `~/.aaio-home`;
plus `init`'s candidate list and automatic choice.

Each script carries its own copy of the `default_home()` logic (the project has no shared library), so every script is tested here,
so none of them drifts quietly.
"""
import importlib.util
import os
import shutil
import tempfile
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

READERS = (
    "instance/watch.py", "instance/recruit.py", "instance/uninstall.py",
    "instance/get_lock.py", "observer/observer.py",
)


def load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INIT = load("init_under_test_home", "instance/init.py")


def without_env() -> dict:
    return {k: v for k, v in os.environ.items() if k != "AAIO_HOME"}


class DefaultHome(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_env_wins(self):
        with mock.patch.dict(os.environ, {"AAIO_HOME": str(self.tmp / "env")}):
            self.assertEqual(INIT.default_home(), self.tmp / "env")

    def test_pointer_used_when_no_env(self):
        pointer = self.tmp / ".aaio-home-path"
        pointer.write_text(str(self.tmp / "pointed") + "\n", encoding="utf-8")
        with mock.patch.dict(os.environ, without_env(), clear=True):
            with mock.patch.object(INIT, "HOME_POINTER", pointer):
                self.assertEqual(INIT.default_home(), self.tmp / "pointed")

    def test_fallback_is_default_dir(self):
        with mock.patch.dict(os.environ, without_env(), clear=True):
            with mock.patch.object(INIT, "HOME_POINTER", self.tmp / "absent"):
                self.assertEqual(INIT.default_home(), Path.home() / ".aaio-home")

    def test_each_reader_honors_the_pointer(self):
        """Every script's copy of `default_home()` must honor the repo root's pointer."""
        pointer = self.tmp / ".aaio-home-path"
        pointer.write_text(str(self.tmp / "pointed") + "\n", encoding="utf-8")
        for rel in READERS:
            mod = load("mod_" + rel.replace("/", "_").replace(".", "_"), rel)
            with mock.patch.dict(os.environ, without_env(), clear=True):
                with mock.patch.object(mod, "HOME_POINTER", pointer):
                    self.assertEqual(mod.default_home(), self.tmp / "pointed", rel)


class InitSelection(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_candidate_order_and_locations(self):
        cands = INIT.home_candidates()
        self.assertEqual(cands[0], Path.home() / ".aaio-home")
        self.assertEqual(cands[2], INIT.REPO / ".aaio-home", "the third candidate does not depend on HOME")
        self.assertEqual(cands[3], Path.home() / ".cache" / "aaio-home")

    def test_writable_dir_creates_it(self):
        target = self.tmp / "a" / "b"
        self.assertTrue(INIT.writable_dir(target))
        self.assertTrue(target.is_dir())

    def test_writable_dir_refuses_unwritable(self):
        with mock.patch.object(Path, "mkdir", side_effect=PermissionError):
            self.assertFalse(INIT.writable_dir(self.tmp / "x"))

    def test_pick_home_prefers_existing_pointer(self):
        pointer = self.tmp / ".aaio-home-path"
        pointed = self.tmp / "pointed"
        pointed.mkdir()
        pointer.write_text(str(pointed) + "\n", encoding="utf-8")
        with mock.patch.object(INIT, "HOME_POINTER", pointer):
            self.assertEqual(INIT.pick_home(), pointed)

    def test_pick_home_falls_through_to_candidates(self):
        with mock.patch.object(INIT, "HOME_POINTER", self.tmp / "absent"):
            with mock.patch.object(INIT, "home_candidates", lambda: [self.tmp / "cand"]):
                self.assertEqual(INIT.pick_home(), self.tmp / "cand")

    def test_all_candidates_unwritable_exits(self):
        with mock.patch.object(INIT, "HOME_POINTER", self.tmp / "absent"):
            with mock.patch.object(INIT, "home_candidates", lambda: [self.tmp / "cand"]):
                with mock.patch.object(INIT, "writable_dir", lambda _p: False):
                    with self.assertRaises(SystemExit):
                        INIT.pick_home()


class UninstallPointer(unittest.TestCase):
    """When `uninstall --purge` removes the global dir, a pointer pointing at it is removed too."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.uninstall = load("uninstall_under_test", "instance/uninstall.py")

    def test_pointer_removed_when_it_matches(self):
        home = self.tmp / "home"
        home.mkdir()
        pointer = self.tmp / ".aaio-home-path"
        pointer.write_text(str(home) + "\n", encoding="utf-8")
        with mock.patch.object(self.uninstall, "HOME_POINTER", pointer):
            self.uninstall.remove_pointer(home)
        self.assertFalse(pointer.exists())

    def test_pointer_kept_when_it_points_elsewhere(self):
        pointer = self.tmp / ".aaio-home-path"
        pointer.write_text(str(self.tmp / "other") + "\n", encoding="utf-8")
        with mock.patch.object(self.uninstall, "HOME_POINTER", pointer):
            self.uninstall.remove_pointer(self.tmp / "home")
        self.assertTrue(pointer.exists())


if __name__ == "__main__":
    unittest.main()
