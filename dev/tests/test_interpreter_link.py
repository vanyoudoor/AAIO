#!/usr/bin/env python3
"""init does not change the repo; the interpreter lands only in installed copies, via the global dir's `bin/python` link.

Guards four things:
  1. before and after running init (and recruit), not one byte of the repo's `.py` files changes;
  2. the global dir has a `bin/python` link pointing at an interpreter that can run this project;
  3. everything installed (global scripts, the global entry, `--bin` entries, scripts recruit puts into instances) points at that link;
  4. a broken link is reported by `init --check` and fixed by rerunning init; repo sources all use `#!/usr/bin/env python3`.
"""
import hashlib
import os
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
INIT = REPO / "instance" / "init.py"
RECRUIT = REPO / "instance" / "recruit.py"


def repo_snapshot() -> dict:
    """Digest of every `.py` in the repo (skipping hidden dirs and __pycache__)."""
    out = {}
    for path in sorted(REPO.rglob("*.py")):
        rel = path.relative_to(REPO)
        if any(p.startswith(".") or p == "__pycache__" for p in rel.parts):
            continue
        out[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def first_line(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("\n", 1)[0]


class InterpreterLink(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.home, cls.bin, cls.inst = root / "home", root / "bin", root / "proj"
        cls.before = repo_snapshot()
        env = {**os.environ, "AAIO_HOME": str(cls.home)}
        cls.init = subprocess.run([sys.executable, str(INIT), "--home", str(cls.home), "--bin", str(cls.bin)],
                                  capture_output=True, text=True, env=env, timeout=120)
        cls.recruit = subprocess.run([sys.executable, str(RECRUIT), str(cls.inst), "--home", str(cls.home)],
                                     capture_output=True, text=True, env=env, timeout=120)
        cls.after = repo_snapshot()
        cls.link = cls.home / "bin" / "python"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_init_and_recruit_ran(self):
        self.assertEqual(self.init.returncode, 0, self.init.stderr + self.init.stdout)
        self.assertEqual(self.recruit.returncode, 0, self.recruit.stderr + self.recruit.stdout)

    def test_registry_script_is_not_installed_and_old_copies_go(self):
        self.assertFalse((self.home / "registry.py").exists(), "recruit and the observer use the repo's registry.py")
        env = {**os.environ, "AAIO_HOME": str(self.home)}
        old = self.home / "registry.py"
        shutil.copy2(REPO / "instance" / "registry.py", old)          # what an earlier init installed
        rerun = subprocess.run([sys.executable, str(INIT), "--home", str(self.home), "--bin", str(self.bin)],
                               capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(rerun.returncode, 0, rerun.stderr + rerun.stdout)
        self.assertFalse(old.exists())
        self.assertIn("removed retired script: registry.py", rerun.stdout)
        old.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")   # not ours: left alone
        rerun = subprocess.run([sys.executable, str(INIT), "--home", str(self.home), "--bin", str(self.bin)],
                               capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(rerun.returncode, 0, rerun.stderr + rerun.stdout)
        self.assertTrue(old.exists())
        old.unlink()

    def test_repo_untouched(self):
        changed = [k for k in self.before if self.before[k] != self.after.get(k)]
        self.assertEqual(changed, [], "init / recruit must not change files in the repo")

    def test_repo_shebangs_are_env(self):
        bad = []
        for rel in self.before:
            line = first_line(REPO / rel)
            if line.startswith("#!") and "python" in line and line != "#!/usr/bin/env python3":
                bad.append(f"{rel}: {line}")
        self.assertEqual(bad, [], "repo sources all use `#!/usr/bin/env python3`")

    def test_zip_without_execute_bits_and_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, home, workspace = root / "repo", root / "home", root / "demo"
            for name in ("instance", "adapters"):
                shutil.copytree(REPO / name, repo / name, ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copyfile(REPO / "config.toml", repo / "config.toml")
            for path in repo.rglob("*.py"):
                path.chmod(0o644)
            env = dict(os.environ, HOME=str(root), AAIO_HOME=str(home))
            def run(*cmd):
                result = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            run(sys.executable, repo / "instance/init.py", "--home", home, "--bin", root / "bin")
            target = (home / "bin/python").readlink()
            run(root / "bin/init.py", "--home", home, "--bin", root / "bin")
            self.assertEqual((home / "bin/python").readlink(), target)
            run(home / "recruit.py", workspace)
            inst = workspace / ".aaio"
            for path in (home / "watch.py", home / "get_lock.py",
                         inst / "ops.py", inst / "roster.py", inst / "runtime/run.py"):
                self.assertTrue(os.access(path, os.X_OK), path)
            run(home / "watch.py", "--help")
            (inst / "roster.py").chmod(0o644)
            run(home / "recruit.py", "--upgrade", workspace)
            run(inst / "roster.py")
            self.assertFalse(os.access(repo / "instance/watch.py", os.X_OK))

    def test_link_points_to_working_python(self):
        self.assertTrue(self.link.is_symlink(), self.link)
        proc = subprocess.run([str(self.link), "-c", "import tomllib, sys; print(sys.version_info >= (3, 11))"],
                              capture_output=True, text=True)
        self.assertEqual(proc.stdout.strip(), "True", proc.stderr)

    def test_global_copies_use_link(self):
        for name in ("watch.py", "get_lock.py"):
            self.assertEqual(first_line(self.home / name), f"#!{self.link}", name)

    def test_entries_use_link(self):
        self.assertIn(f'exec "{self.link}"', (self.home / "recruit.py").read_text(encoding="utf-8"))
        self.assertIn(f'exec "{self.link}"', (self.bin / "recruit.py").read_text(encoding="utf-8"))

    def test_instance_scripts_use_link(self):
        inst = self.inst / ".aaio"
        for rel in ("runtime/run.py", "roster.py", "ops.py"):
            self.assertEqual(first_line(inst / rel), f"#!{self.link}", rel)
        proc = subprocess.run([str(inst / "roster.py")], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_check_reports_broken_link_and_init_repairs(self):
        env = {**os.environ, "AAIO_HOME": str(self.home)}
        check = [sys.executable, str(INIT), "--home", str(self.home), "--check"]
        ok = subprocess.run(check, capture_output=True, text=True, env=env, timeout=120)
        self.assertIn("✔ interpreter link", ok.stdout)
        target = os.readlink(self.link)
        self.link.unlink()
        self.link.symlink_to(str(self.home / "no-such-python"))
        try:
            bad = subprocess.run(check, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(bad.returncode, 1, bad.stdout)
            self.assertIn("✘ interpreter link", bad.stdout)
            again = subprocess.run([sys.executable, str(INIT), "--home", str(self.home), "--bin", str(self.bin)],
                                   capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertTrue(os.path.exists(self.link))
        finally:
            if not os.path.exists(self.link):
                self.link.unlink()
                self.link.symlink_to(target)


if __name__ == "__main__":
    unittest.main()
