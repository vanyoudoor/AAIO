"""Every command-line script answers `--help` with a real help text: exit 0, a usage line, and each option in
the usage line mentioned again below it (not only the one-line usage). Needs 3.11+."""
import re
import socket
import tempfile
import subprocess
import sys
import unittest
from pathlib import Path


def _repo_root(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "instance" / "init.py").is_file():
            return p
    raise RuntimeError("repo root not found")


REPO = _repo_root(Path(__file__).resolve().parent)
SCRIPTS = ["instance/init.py", "instance/recruit.py", "instance/watch.py", "instance/uninstall.py",
           "instance/get_lock.py", "observer/observer.py", "observer/ui/serve.py",
           "instance/runtime/ops.py", "instance/runtime/roster.py"]


class Help(unittest.TestCase):
    def test_observer_port_errors(self):
        with tempfile.TemporaryDirectory() as home, socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            for rel in ("observer/observer.py", "observer/ui/serve.py"):
                for port, message in [(busy.getsockname()[1], "already in use"), (65536, "65535")]:
                    with self.subTest(script=rel, port=port):
                        r = subprocess.run([sys.executable, str(REPO / rel), "--home", home, "--port", str(port)],
                                           capture_output=True, text=True, timeout=10)
                        self.assertNotEqual(r.returncode, 0)
                        self.assertIn(message, r.stderr)
                        self.assertIn("--port", r.stderr)
                        self.assertNotIn("Traceback", r.stderr)

    def test_every_script_explains_its_options(self):
        for rel in SCRIPTS:
            with self.subTest(script=rel):
                r = subprocess.run([sys.executable, str(REPO / rel), "--help"], capture_output=True, text=True,
                                   timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(r.stdout.startswith("usage: "), r.stdout[:80])
                usage, _, body = r.stdout.partition("\n\n")
                self.assertGreater(len(body.strip().splitlines()), 3, f"{rel}: only a usage line")
                for option in sorted(set(re.findall(r"--[a-z][a-z-]*", usage))):
                    self.assertRegex(body, rf"{re.escape(option)}\b", f"{rel}: {option} is not explained")


if __name__ == "__main__":
    unittest.main()
