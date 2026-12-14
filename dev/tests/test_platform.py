"""the fallback paths off Linux (macOS). On Linux, `sys.platform` is faked as darwin to take those branches."""
import ast
import importlib.util
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'instance'))
sys.path.insert(0, str(REPO / 'instance' / 'runtime'))
sys.path.insert(0, str(REPO / 'observer'))      # jobs.py

# Which files carry a copy of proc_cmdline, and which a copy of the process-tree fallback (scripts are copied independently into instance/global dirs, so each carries its own)
CMDLINE_COPIES = ["instance/runtime/run.py", "instance/runtime/deliver.py", "instance/watch.py", "instance/runtime/ops.py",
                  "instance/runtime/roster.py", "instance/recruit.py", "observer/jobs.py",
                  "observer/observer_data.py"]
TREE_COPIES = ["instance/runtime/run.py", "instance/runtime/ops.py", "observer/jobs.py"]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def func_source(rel, name):
    src = (REPO / rel).read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(src, node)
    return None


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return out.returncode == 0 and bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")


# A background process in its own session; not using util-linux's setsid command (macOS lacks it)
DETACHED = (f"{sys.executable} -c 'import os, time; os.setsid(); time.sleep(300)' & echo $! > {{pidfile}}")


class Copies(unittest.TestCase):
    def test_every_copy_is_identical(self):
        for name, files in (("proc_cmdline", CMDLINE_COPIES), ("_ps_rows", TREE_COPIES),
                            ("tree_snapshot", TREE_COPIES), ("kill_snapshot", TREE_COPIES)):
            first = func_source(files[0], name)
            self.assertIsNotNone(first, (name, files[0]))
            for rel in files[1:]:
                self.assertEqual(func_source(rel, name), first, f"{name} in {rel} differs from {files[0]}")

    def test_no_direct_proc_reads_left(self):
        for rel in CMDLINE_COPIES:
            src = (REPO / rel).read_text(encoding="utf-8")
            body = src.replace(func_source(rel, "proc_cmdline"), "")
            self.assertNotIn("/cmdline", body, rel)


class ProcCmdline(unittest.TestCase):
    def setUp(self):
        self.mod = load("plat_run", REPO / "instance" / "runtime" / "run.py")

    def test_ps_fallback_sees_marker(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "MARKER-d178"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        deadline = time.time() + 5          # when Popen returns the child may not have finished exec, so the command line is empty
        while "MARKER-d178" not in (linux := self.mod.proc_cmdline(proc.pid)) and time.time() < deadline:
            time.sleep(0.02)
        with mock.patch.object(sys, "platform", "darwin"):
            mac = self.mod.proc_cmdline(proc.pid)
            self.assertTrue(self.mod.is_ours(proc.pid, "MARKER-d178"))
        self.assertIn("MARKER-d178", linux)
        self.assertIn("MARKER-d178", mac)

    def test_ps_fallback_missing_pid_raises_oserror(self):
        proc = subprocess.Popen(["true"])
        proc.wait()
        with mock.patch.object(sys, "platform", "darwin"):
            with self.assertRaises(OSError):
                self.mod.proc_cmdline(proc.pid)
            self.assertFalse(self.mod.is_ours(proc.pid, "true"))


class KillTree(unittest.TestCase):
    """A grandchild in its own session: on Linux without a namespace the process group cannot reach it; off Linux the fallback kills it by snapshot."""

    def spawn(self, tmp):
        pidfile = Path(tmp) / "grandchild"
        proc = subprocess.Popen(["bash", "-c", DETACHED.format(pidfile=pidfile) + "; sleep 300"],
                                start_new_session=True)
        end = time.monotonic() + 5
        while not (pidfile.is_file() and pidfile.read_text().strip()):
            self.assertLess(time.monotonic(), end)
            time.sleep(.02)
        grand = int(pidfile.read_text())
        self.addCleanup(lambda: os.kill(grand, signal.SIGKILL) if alive(grand) else None)
        return proc, grand

    def check(self, rel, name):
        mod = load(name, REPO / rel)
        with tempfile.TemporaryDirectory() as tmp:
            proc, grand = self.spawn(tmp)
            with mock.patch.object(mod, "NO_PROC", True):
                mod.kill_tree(proc.pid)
            proc.wait(timeout=5)
            end = time.monotonic() + 3
            while alive(grand) and time.monotonic() < end:
                time.sleep(.05)
            self.assertFalse(alive(grand), f"{rel}: the grandchild in its own session was not cleaned up")

    def test_run_kill_tree(self):
        self.check("instance/runtime/run.py", "plat_run_k")

    def test_ops_kill_tree(self):
        self.check("instance/runtime/ops.py", "plat_ops_k")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the control only makes sense on Linux")
    def test_linux_path_unchanged_leaves_it(self):
        """Control: without the fallback (Linux as is) this grandchild really is out of reach, showing the test above tests the fallback itself."""
        mod = load("plat_run_l", REPO / "instance" / "runtime" / "run.py")
        with tempfile.TemporaryDirectory() as tmp:
            proc, grand = self.spawn(tmp)
            mod.kill_tree(proc.pid)
            proc.wait(timeout=5)
            self.assertTrue(alive(grand))

    def test_snapshot_skips_reused_pid(self):
        mod = load("plat_run_r", REPO / "instance" / "runtime" / "run.py")
        proc = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        mod.kill_snapshot({proc.pid: "Thu Jan  1 00:00:00 1970"})
        self.assertIsNone(proc.poll())


class JobsGuard(unittest.TestCase):
    def test_guard_reaps_detached_grandchild_without_subreaper(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "g"
            code = ("import sys, runpy; sys.platform = 'darwin'; "
                    f"sys.argv = [{str(REPO / 'observer' / 'jobs.py')!r}, '--guard', sys.argv[1], sys.argv[2]]; "
                    f"sys.path.insert(0, {str(REPO / 'instance')!r}); sys.path.insert(0, {str(REPO / 'instance' / 'runtime')!r}); "
                    f"runpy.run_path({str(REPO / 'observer' / 'jobs.py')!r}, run_name='__main__')")
            cmd = DETACHED.format(pidfile=pidfile) + "; sleep 1.5"
            r = subprocess.run([sys.executable, "-c", code, str(os.getpid()), cmd], timeout=20)
            self.assertEqual(r.returncode, 0)
            grand = int(pidfile.read_text())
            self.addCleanup(lambda: os.kill(grand, signal.SIGKILL) if alive(grand) else None)
            end = time.monotonic() + 3
            while alive(grand) and time.monotonic() < end:
                time.sleep(.05)
            self.assertFalse(alive(grand))


class JobsSocketFile(unittest.TestCase):
    def test_file_socket_roundtrip_and_stale_cleanup(self):
        import jobs
        import jobs_client
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sys, "platform", "darwin"):
            home = Path(tmp) / "home"
            home.mkdir()
            inst = Path(tmp) / "t" / ".aaio"
            (inst / "local").mkdir(parents=True)
            (inst / "IDENTITY.md").touch()
            (home / "registry.toml").write_text(f'[[instance]]\nname = "t"\npath = "{inst}"\nrole = "worker"\n')
            sock = home / "jobs.sock"
            self.assertEqual(jobs_client.address(home), str(sock.resolve()))
            # Off: the file is missing → reports "not started"
            self.assertEqual(jobs_client.request(home, inst, "list")["error"], jobs_client.OFF)
            # A dead socket file left from last time: does not block starting
            dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            dead.bind(str(sock))
            dead.close()
            ex = jobs.Executor(home)
            self.addCleanup(ex.stop)
            with mock.patch.object(jobs, "address", jobs_client.address):
                self.assertTrue(ex.start()["ok"])
                self.assertEqual(sock.stat().st_mode & 0o777, 0o600)
                self.assertTrue(jobs_client.request(home, inst, "list")["ok"])
                # Someone already listening: a second one cannot start
                other = jobs.Executor(home)
                self.assertFalse(other.start()["ok"])
                ex.stop()
            self.assertFalse(sock.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "only Linux has abstract sockets")
    def test_linux_address_still_abstract(self):
        import jobs_client
        self.assertTrue(jobs_client.address(Path("/tmp")).startswith("\0"))


if __name__ == "__main__":
    unittest.main()
