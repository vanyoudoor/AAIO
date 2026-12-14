"""setup.py: guided deployment. A fake pi sits on PATH; global dir, entries, instance and pi's config dir are all in temp dirs."""
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETUP = REPO / "setup.py"

FAKE_PI = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_PI_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
fail = os.environ.get("FAKE_PI_FAIL")
msg = {"role": "assistant", "content": [{"type": "text", "text": "OK"}],
       "stopReason": "error" if fail else "stop"}
if fail:
    msg["errorMessage"] = "401 invalid api key"
print(json.dumps({"type": "message_end", "message": msg}))
print(json.dumps({"type": "agent_end"}))
'''


class Setup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fakebin = self.tmp / "fakebin"
        self.fakebin.mkdir()
        pi = self.fakebin / "pi"
        pi.write_text(FAKE_PI, encoding="utf-8")
        pi.chmod(0o755)
        self.home, self.bin = self.tmp / "home", self.tmp / "bin"
        self.ws, self.pidir = self.tmp / "demo", self.tmp / "pi-agent"
        self.log = self.tmp / "pi.log"

    def env(self, **extra):
        env = dict(os.environ, PATH=f"{self.fakebin}:/usr/bin:/bin", PI_CODING_AGENT_DIR=str(self.pidir),
                   FAKE_PI_LOG=str(self.log), HOME=str(self.tmp / "userhome"))
        env.pop("AAIO_HOME", None)
        env.update(extra)
        return env

    def setup(self, answers, *args, **env):
        # New session, no controlling terminal: getpass can only read stdin and never grabs the real terminal
        return subprocess.run(
            [sys.executable, str(SETUP), "--home", str(self.home), "--bin", str(self.bin),
             "--workspace", str(self.ws), "--no-start", "--no-browser", *args],
            input="\n".join(answers) + "\n", capture_output=True, text=True, env=self.env(**env),
            start_new_session=True, timeout=120)

    def test_fresh_install_end_to_end(self):
        r = self.setup(["y", "1", "sk-test-123"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("sk-test-123", r.stdout + r.stderr)
        auth = self.pidir / "auth.json"
        self.assertEqual(json.loads(auth.read_text())["anthropic"], {"type": "api_key", "key": "sk-test-123"})
        self.assertEqual(stat.S_IMODE(auth.stat().st_mode), 0o600)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertNotIn("--provider", calls[0])
        self.assertEqual(calls[0][calls[0].index("--model") + 1], "anthropic/claude-haiku-4-5")
        config = (self.home / "config.toml").read_text()
        self.assertIn('model = "anthropic/claude-haiku-4-5"', config)
        inst = self.ws / ".aaio"
        self.assertEqual((inst / "local" / "adapter").read_text().strip(), "pi")
        welcome = list((inst / "inbox").glob("*-welcome.md"))
        self.assertEqual(len(welcome), 1)
        text = welcome[0].read_text()
        self.assertTrue(text.startswith("from: @user\n\n"))
        self.assertNotIn("key", text.lower().replace("keep", ""))       # the welcome message does not mention credentials
        self.assertTrue((self.bin / "recruit.py").exists())

    def test_rerun_reuses_login_and_agent(self):
        self.assertEqual(self.setup(["y", "1", "sk-a"]).returncode, 0)
        r = self.setup(["y", "y"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("already", r.stdout)
        self.assertEqual(len(list((self.ws / ".aaio" / "inbox").glob("*-welcome.md"))), 1)
        self.assertEqual((self.home / "config.toml").read_text().count("anthropic/claude-haiku-4-5"), 1)

    def test_preserve_custom_config_and_use_selected_model(self):
        subprocess.run([sys.executable, str(REPO / "instance/init.py"), "--home", str(self.home),
                        "--bin", str(self.bin)], check=True, capture_output=True)
        original = '[config1]\nadapter = "pi"\ncommand = "custom"\n'
        cfg = self.home / "config.toml"
        cfg.write_text(original)
        r = self.setup(["y", "5", "sk-a"], "--model", "openai/gpt-4.1-mini")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(cfg.read_text().startswith(original))
        self.assertIn('model = "openrouter/openai/gpt-4.1-mini"', cfg.read_text())
        self.assertEqual((self.ws / ".aaio/local/config").read_text().strip(), "config-setup-1")
        self.assertIn("openrouter/openai/gpt-4.1-mini", json.loads(self.log.read_text()))

    def test_declining_changes_nothing(self):
        r = self.setup(["n"])
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.home.exists() or self.ws.exists() or self.pidir.exists())

    def test_non_empty_workspace_refused_up_front(self):
        self.ws.mkdir()
        (self.ws / "notes.txt").write_text("mine")
        r = self.setup(["y"])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not empty", r.stderr)
        self.assertFalse(self.home.exists())

    def test_bad_key_stops_before_install(self):
        r = self.setup(["y", "2", "sk-bad", "", "n"], FAKE_PI_FAIL="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("invalid api key", r.stdout)
        self.assertFalse(self.home.exists())

    def test_missing_pi_and_node(self):
        (self.fakebin / "pi").unlink()
        r = self.setup(["y"], PATH=str(self.fakebin))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Node.js", r.stderr)

    def test_busy_port_stops_before_pi_or_install(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            r = subprocess.run(
                [sys.executable, str(SETUP), "--home", str(self.home), "--bin", str(self.bin),
                 "--workspace", str(self.ws), "--port", str(listener.getsockname()[1]), "--no-browser"],
                input="y\n", capture_output=True, text=True, env=self.env(), start_new_session=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--port", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        for path in (self.pidir, self.home, self.ws, self.log):
            self.assertFalse(path.exists(), path)

    def test_blank_confirmation_changes_nothing(self):
        r = self.setup(["", "1", "example"])
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.pidir.exists() or self.home.exists() or self.log.exists())

    def test_preflight_before_login(self):
        self.home = self.tmp / "bad home"
        r = self.setup(["y", "1", "example"])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("whitespace", r.stderr)
        self.assertFalse(self.pidir.exists() or self.log.exists() or self.home.exists())

    def test_existing_logins_not_overwritten(self):
        self.pidir.mkdir()
        path = self.pidir / "auth.json"
        for content in ("{", "[]"):
            path.write_text(content)
            r = self.setup(["y", "1", "example"])
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("login store", r.stderr)
            self.assertEqual(path.read_text(), content)
            self.assertFalse(self.log.exists())

    def test_unknown_provider(self):
        r = self.setup(["y"], "--provider", "nope")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Unknown provider", r.stderr)


if __name__ == "__main__":
    unittest.main()
