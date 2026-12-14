"""Install, upgrade and uninstall are verified only inside throwaway HOME, bin and instance dirs."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

MANAGER = Path(__file__).resolve().parents[2] / "instance"


class InstallSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home, self.bin = self.root / "global", self.root / "entries"

    def call(self, script="init", *args, ok=True):
        cmd = [sys.executable, MANAGER / (script + ".py"), "--home", self.home]
        if script != "recruit":
            cmd += ["--bin", self.bin]
        r = subprocess.run([*cmd, *args], env=dict(os.environ, HOME=str(self.root)),
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, umask=0o022)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)

    def test_conflict_preflight_all_entries(self):
        self.bin.mkdir()
        last = self.bin / "serve.py"
        last.write_text("other")
        self.call(ok=False)
        self.assertEqual(last.read_text(), "other")
        self.assertFalse((self.bin / "init.py").exists())
        self.assertFalse((self.home / "config.toml").exists())

    def test_check_with_bin_reports_conflict_before_creating_home(self):
        self.bin.mkdir()
        entry = self.bin / "serve.py"
        entry.write_text("other")
        r = subprocess.run([sys.executable, MANAGER / "init.py", "--home", self.home, "--bin", self.bin, "--check"],
                           env=dict(os.environ, HOME=str(self.root)), capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("entry name already taken", r.stderr)
        self.assertIn(str(entry), r.stderr)
        self.assertFalse(self.home.exists())
        self.assertEqual(entry.read_text(), "other")

    def test_link_not_followed(self):
        self.bin.mkdir()
        target = self.root / "keep"
        target.write_text("other")
        (self.bin / "serve.py").symlink_to(target)
        self.call(ok=False)
        self.assertEqual(target.read_text(), "other")

    def test_unrelated_home(self):
        self.home.mkdir()
        keep = self.home / ".write-probe"
        keep.write_text("other")
        self.call(ok=False)
        self.call("uninstall", "--purge", "--yes", ok=False)
        self.assertEqual(keep.read_text(), "other")

    def test_spaces(self):
        self.home = self.root / "not supported"
        self.call(ok=False)
        self.assertFalse(self.bin.exists())

    def test_purge_requires_confirmation(self):
        self.call()
        self.call("uninstall", "--purge", ok=False)
        self.assertTrue(self.home.is_dir())
        foreign = self.bin / "serve.py"
        foreign.write_text("#!/bin/sh\n# unrelated, merely mentions AAIO entry\n")   # not ours: the mark text is not our line 2
        self.call("uninstall", "--purge", "--yes")
        self.assertFalse(self.home.exists())
        self.assertTrue(foreign.exists())
        self.assertFalse((self.bin / "init.py").exists())

    def test_marker_bound_to_path(self):
        self.call()
        old = self.home
        self.home = self.root / "copy"
        shutil.copytree(old, self.home, symlinks=True)
        self.call("uninstall", "--purge", "--yes", ok=False)
        self.assertTrue(self.home.exists())

    def test_second_home_cannot_take_entries(self):
        self.call()
        first = self.home
        self.home = self.root / "second"
        self.call(ok=False)
        b = self.bin
        self.bin = self.root / "bin2"
        self.call()
        self.bin = b
        self.call("uninstall", "--purge", "--yes")
        self.assertIn(str(first), (b / "init.py").read_text())

    def test_legacy_reinstall(self):
        self.call()
        (self.home / ".aaio-install").unlink()
        for entry in self.bin.iterdir():
            entry.write_text("".join(line for line in entry.read_text().splitlines(True)
                                     if not line.startswith("# AAIO home:")))
        cfg = self.home / "config.toml"
        cfg.write_text("# retained")
        cfg.chmod(0o644)
        self.home.chmod(0o755)
        self.call("uninstall", "--purge", "--yes", ok=False)
        self.call()
        self.assertEqual(cfg.read_text(), "# retained")
        self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        self.assertTrue((self.home / ".aaio-install").exists())

    def test_check_flags_entry_pointing_at_a_moved_script(self):
        """entries written before the restructure run <repo>/manager/…; --check must not call them OK."""
        self.call()
        self.call("init", "--check")
        entry = self.home / "recruit.py"
        text = entry.read_text(encoding="utf-8")
        entry.write_text(text.replace("/instance/recruit.py", "/manager/recruit.py"), encoding="utf-8")
        r = subprocess.run([sys.executable, MANAGER / "init.py", "--home", self.home, "--bin", self.bin, "--check"],
                           env=dict(os.environ, HOME=str(self.root)), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no longer exists", r.stdout)

    def test_private_modes_and_upgrade_check(self):
        self.call()
        project = self.root / "project"
        self.call("recruit", project)
        inst = project / ".aaio"
        key = inst / "local/key"
        for path, mode in ((inst, 0o700), (key, 0o600), (self.home, 0o700),
                           (self.home / "config.toml", 0o600)):
            self.assertEqual(path.stat().st_mode & 0o777, mode)
        key.chmod(0o644)
        inst.chmod(0o755)
        self.call("recruit", "--upgrade", "--check", project)
        self.assertEqual(key.stat().st_mode & 0o777, 0o644)
        self.call("recruit", "--upgrade", project)
        self.assertEqual(inst.stat().st_mode & 0o777, 0o700)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
