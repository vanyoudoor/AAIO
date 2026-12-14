"""recruit.py's block choice: what `--config` accepts, whether the block name written into the instance is right, whether a missing block is blocked.

The pure-function cases call `recruit.py` directly; the end-to-end ones **really run** recruit (temp home + temp target dir,
never touching the real `~/.aaio-home`), looking only at the written `local/config` and `local/adapter` pointers and the exit code.
"""
import fcntl
import shutil
import json
import time
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(HERE)
RECRUIT = REPO / "instance" / "recruit.py"
sys.path.insert(0, str(REPO / "instance"))
sys.path.insert(0, str(REPO / "instance" / "runtime"))

import recruit  # noqa: E402  (just for those pure functions)


class BlockName(unittest.TestCase):
    """`--config <value>` → block name."""

    def test_digits_become_configN(self):
        self.assertEqual(recruit.block_name("1"), "config1")
        self.assertEqual(recruit.block_name("12"), "config12")

    def test_full_name_kept(self):
        self.assertEqual(recruit.block_name("config2"), "config2")

    def test_blank_means_first_block(self):
        self.assertEqual(recruit.block_name(""), "")
        self.assertEqual(recruit.block_name(None), "")

    def test_spaces_ignored(self):
        self.assertEqual(recruit.block_name(" 3 "), "config3")


class ConfigBlocks(unittest.TestCase):
    """Which blocks the global config.toml has (the criterion must match the adapter side)."""

    def test_reads_blocks_in_file_order(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "config.toml").write_text(
                "[config2]\nmodel = 'b'\n\n[limits]\nmax = 1\n\n[config1]\nmodel = 'a'\n",
                encoding="utf-8")
            self.assertEqual(list(recruit.config_blocks(home)), ["config2", "config1"])

    def test_no_file_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(recruit.config_blocks(Path(d)), {})

    def test_broken_toml_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "config.toml").write_text("this is not TOML ][", encoding="utf-8")
            self.assertEqual(recruit.config_blocks(home), {})

    def test_non_table_config_keys_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "config.toml").write_text("config1 = 'not a block, a string'\n[config2]\nx = 1\n",
                                              encoding="utf-8")
            self.assertEqual(list(recruit.config_blocks(home)), ["config2"])


class BlockMarks(unittest.TestCase):
    """The `adapter = "…"` mark on blocks: readable, and blocks are picked by it."""

    def test_marks_read_and_unmarked_is_blank(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "config.toml").write_text(
                '[config1]\nadapter = "claude"\nmodel = ""\n\n[config2]\nmodel = "gpt-4o"\n',
                encoding="utf-8")
            self.assertEqual(recruit.config_blocks(home), {"config1": "claude", "config2": ""})

    def test_pick_prefers_own_adapter(self):
        blocks = {"config1": "pi", "config2": "claude", "config3": ""}
        self.assertEqual(recruit.pick_block(blocks, "claude"), "config2")
        self.assertEqual(recruit.pick_block(blocks, "pi"), "config1")
        self.assertEqual(recruit.pick_block(blocks, "whoever"), "config3")   # unmarked ones are for anyone

    def test_pick_empty_when_all_taken(self):
        self.assertEqual(recruit.pick_block({"config1": "pi"}, "claude"), "")
        self.assertEqual(recruit.pick_block({}, "claude"), "")


class EndToEnd(unittest.TestCase):
    """Really run recruit: the block name must land in the instance's `local/config` pointer, and a missing block must be blocked on the spot."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        # With the root table present, recruit treats the global dir as complete (saves running init)
        (self.home / "registry.toml").write_text("# top-level table\n", encoding="utf-8")
        (self.home / "config.toml").write_text(
            '[config1]\nadapter = "pi"\nmodel = "a"\n\n'
            '[config2]\nadapter = "pi"\nmodel = "b"\n', encoding="utf-8")

    def run_recruit(self, target, *args):
        return subprocess.run(
            [sys.executable, str(RECRUIT), str(target), "--home", str(self.home), *args],
            capture_output=True, text=True)

    def pointer(self, target, name):
        """The value of one pointer in the instance (`local/config` / `local/adapter`); None if not written."""
        path = target / ".aaio" / "local" / name
        return path.read_text(encoding="utf-8").strip() if path.exists() else None

    def block_of(self, target):
        return self.pointer(target, "config")

    def adapter_of(self, target):
        return self.pointer(target, "adapter")

    def test_chosen_block_written(self):
        target = self.tmp / "inst1"
        r = self.run_recruit(target, "--config", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.block_of(target), "config2")

    def test_default_writes_the_picked_block(self):
        """Without `--config`: the block picked by mark is **written into the instance** (no more "look at the first block at run time")."""
        target = self.tmp / "inst2"
        r = self.run_recruit(target)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.block_of(target), "config1")
        self.assertIn("config1", r.stdout)                     # says which block it picked

    def test_unknown_block_refused(self):
        target = self.tmp / "inst3"
        r = self.run_recruit(target, "--config", "9")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("config9", r.stdout + r.stderr)          # reports the normalized block name
        self.assertIn("config1", r.stdout + r.stderr)          # and lists the existing blocks
        self.assertFalse(target.exists())                      # no half-built instance

    def test_full_block_name_also_accepted(self):
        target = self.tmp / "inst4"
        r = self.run_recruit(target, "--config", "config1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.block_of(target), "config1")

    def test_notice_when_home_has_no_blocks(self):
        (self.home / "config.toml").write_text("# only comments, no blocks at all\n", encoding="utf-8")
        target = self.tmp / "inst5"
        r = self.run_recruit(target)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)  # only a hint, not blocked
        self.assertIn("has no [configN] block yet", r.stdout)

    # ── the adapter mark on blocks ────────────────────────────────────

    def test_block_marked_for_other_adapter_refused(self):
        (self.home / "config.toml").write_text(
            '[config1]\nadapter = "pi"\nmodel = "a"\n\n'
            '[config2]\nadapter = "claude"\nmodel = ""\n', encoding="utf-8")
        target = self.tmp / "inst6"
        r = self.run_recruit(target, "--adapter", "claude", "--config", "1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pi", r.stdout + r.stderr)          # says whom that block is for
        self.assertFalse(target.exists())                      # no half-built instance

    def test_picks_own_adapter_block_when_unspecified(self):
        (self.home / "config.toml").write_text(
            '[config1]\nadapter = "pi"\nmodel = "deepseek-chat"\n\n'
            '[config2]\nadapter = "claude"\nmodel = ""\n', encoding="utf-8")
        target = self.tmp / "inst7"
        r = self.run_recruit(target, "--adapter", "claude")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.block_of(target), "config2")   # not blindly the first block
        self.assertIn("config2", r.stdout)                                  # and says so

    def test_unmarked_block_still_usable(self):
        (self.home / "config.toml").write_text(
            '[config1]\nmodel = "a"\n\n[config2]\nadapter = "claude"\nmodel = ""\n',
            encoding="utf-8")
        target = self.tmp / "inst8"
        r = self.run_recruit(target, "--adapter", "pi")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.block_of(target), "config1")   # unmarked ones are for anyone

    def test_all_blocks_taken_only_notice(self):
        (self.home / "config.toml").write_text('[config1]\nadapter = "pi"\nmodel = "a"\n',
                                               encoding="utf-8")
        target = self.tmp / "inst9"
        r = self.run_recruit(target, "--adapter", "claude")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)      # only a hint, not blocked
        self.assertIn("is marked for another adapter", r.stdout)
        self.assertIsNone(self.block_of(target))  # left empty → no pointer, the first block at run time

    # ── which files each adapter carries (the list is in adapter/<name>/MANIFEST.toml) ────────────

    def test_unknown_adapter_refused(self):
        target = self.tmp / "inst10"
        r = self.run_recruit(target, "--adapter", "no-such-adapter")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pi", r.stdout + r.stderr)      # and says which adapters exist
        self.assertFalse(target.exists())                  # no half-built instance

    def test_claude_instance_carries_only_its_run_py(self):
        target = self.tmp / "inst11"
        r = self.run_recruit(target, "--adapter", "claude")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        inst = target / ".aaio"
        self.assertTrue((inst / "runtime" / "run.py").is_file())        # ③ as before
        self.assertTrue((inst / "adapter" / "run.py").is_file())
        self.assertFalse((inst / "adapter" / "assemble.py").exists())   # the black-box adapter carries none of these
        self.assertFalse((inst / "adapter" / "tools").exists())


class IdentityAndRoster(unittest.TestCase):
    """Identity picked by role; `roster.py` goes with the instance and lists peers."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "registry.toml").write_text("# top-level table\n", encoding="utf-8")

    def recruit(self, name, *args):
        return subprocess.run(
            [sys.executable, str(RECRUIT), str(self.tmp / name), "--name", name,
             "--home", str(self.home), *args], capture_output=True, text=True)

    def identity_of(self, name):
        return (self.tmp / name / ".aaio" / "IDENTITY.md").read_text(encoding="utf-8")

    def test_manager_identity_says_it_manages(self):
        r = self.recruit("boss")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = self.identity_of("boss")
        self.assertIn("This level is yours to manage", text)
        self.assertIn("./.aaio/roster.py", text)     # teaches it how to look at workers

    def test_worker_identity_does_not_teach_recruiting(self):
        self.assertEqual(self.recruit("boss").returncode, 0)
        r = self.recruit("hand", "--role", "worker", "--group", "boss")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = self.identity_of("hand")
        self.assertIn("You answer to the manager above you", text)
        self.assertNotIn("only you recruit, assign and chase work", text)
        self.assertIn("./.aaio/roster.py", text)     # both roles can see their group

    def test_instance_starts_with_an_empty_handoff(self):
        """Section 3 of the identity file tells it to read HANDOFF.md: recruit puts an empty one in first."""
        self.assertEqual(self.recruit("solo").returncode, 0)
        handoff = self.tmp / "solo" / ".aaio" / "HANDOFF.md"
        self.assertTrue(handoff.is_file())
        self.assertEqual(handoff.read_text(encoding="utf-8"), "")

    def test_instance_carries_roster(self):
        self.assertEqual(self.recruit("solo").returncode, 0)
        roster = self.tmp / "solo" / ".aaio" / "roster.py"
        self.assertTrue(roster.is_file())
        self.assertTrue(roster.stat().st_mode & 0o100, "roster.py must be directly runnable")

    # ── workers default to the same as their manager ──────────────────────────────────────

    def pointer(self, name, which):
        """The value of one pointer in the instance; None if not written."""
        path = self.tmp / name / ".aaio" / "local" / which
        return path.read_text(encoding="utf-8").strip() if path.exists() else None

    def block_of(self, name):
        return self.pointer(name, "config")

    def adapter_of(self, name):
        return self.pointer(name, "adapter")

    def two_adapter_blocks(self):
        (self.home / "config.toml").write_text(
            '[config1]\nadapter = "claude"\nmodel = "a"\n\n'
            '[config2]\nadapter = "pi"\nmodel = "qwen"\n', encoding="utf-8")

    def test_worker_inherits_adapter_and_block(self):
        """Without --adapter/--config: workers use the same adapter and block as their manager."""
        self.two_adapter_blocks()
        self.assertEqual(self.recruit("boss", "--adapter", "pi", "--config", "2").returncode, 0)
        r = self.recruit("hand", "--role", "worker", "--group", "boss")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.adapter_of("hand"), "pi")
        self.assertEqual(self.block_of("hand"), "config2")
        self.assertIn("following the instance above", r.stdout)                       # and says so
        # pi installs its own driver.
        self.assertTrue((self.tmp / "hand" / ".aaio" / "adapter" / "run.py").is_file())
        self.assertFalse((self.tmp / "hand" / ".aaio" / "adapter" / "assemble.py").exists())

    def test_explicit_adapter_beats_inheritance(self):
        """Explicit arguments override: a group can still mix."""
        self.two_adapter_blocks()
        self.assertEqual(self.recruit("boss", "--adapter", "pi", "--config", "2").returncode, 0)
        r = self.recruit("odd", "--role", "worker", "--group", "boss", "--adapter", "claude")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.adapter_of("odd"), "claude")
        self.assertIn("claude", (self.tmp / "odd" / ".aaio" / "adapter" / "run.py").read_text())

    def test_top_manager_defaults_to_pi(self):
        """A top-level manager has no one to follow: the default pi."""
        self.two_adapter_blocks()
        self.assertEqual(self.recruit("top").returncode, 0)
        self.assertEqual(self.adapter_of("top"), "pi")

    def test_help_lists_the_adapters(self):
        r = subprocess.run([sys.executable, str(RECRUIT), "--help"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        for name in ("claude", "codex", "pi", "agy"):
            self.assertIn(name, r.stdout)

    def test_roster_lists_the_whole_group(self):
        """A worker running roster sees **this group**: one line for the manager + each worker (including itself and peers)."""
        self.assertEqual(self.recruit("boss").returncode, 0)
        for name in ("a", "b"):
            self.assertEqual(self.recruit(name, "--role", "worker", "--group", "boss").returncode, 0)
        r = subprocess.run([sys.executable, str(self.tmp / "a" / ".aaio" / "roster.py")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("◆ boss (manager)", r.stdout)              # the group head is there, with its mark
        self.assertIn("· a (worker, you)", r.stdout)
        self.assertIn("· b (worker)", r.stdout)

    def test_roster_from_the_manager_puts_itself_first(self):
        """A manager running roster: listed in the group too, also with ◆."""
        self.assertEqual(self.recruit("boss").returncode, 0)
        self.assertEqual(self.recruit("a", "--role", "worker", "--group", "boss").returncode, 0)
        r = subprocess.run([sys.executable, str(self.tmp / "boss" / ".aaio" / "roster.py")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("◆ boss (manager, you)", r.stdout)
        self.assertIn("· a (worker)", r.stdout)

    def test_roster_reports_state_and_backlog(self):
        self.assertEqual(self.recruit("boss").returncode, 0)
        self.assertEqual(self.recruit("a", "--role", "worker", "--group", "boss").returncode, 0)
        inst = self.tmp / "a" / ".aaio"
        (inst / "STALLED.md").write_text("# stalled\n", encoding="utf-8")
        (inst / "inbox" / "0001.md").write_text("to: a\n\none\n", encoding="utf-8")
        r = subprocess.run([sys.executable, str(self.tmp / "boss" / ".aaio" / "roster.py")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("stalled", r.stdout)          # who stalled, visible at a glance
        self.assertIn("· a (worker) stalled · inbox 1", r.stdout)

    def test_roster_shows_until_when_on_hold(self):
        """On hold: the parentheses give "until when", not "how long ago"."""
        self.assertEqual(self.recruit("boss").returncode, 0)
        until = time.time() + 3600
        (self.tmp / "boss" / ".aaio" / "local" / "status.json").write_text(
            json.dumps({"state": "hold", "ts": time.time(), "until": until, "reason": "claude usage limit (5 hours)"}),
            encoding="utf-8")
        line = self.roster_of("boss").splitlines()[0]
        self.assertIn(f"on hold (until {time.strftime('%m-%d %H:%M', time.localtime(until))})", line)

    def test_unregistered_instance_is_named_after_its_deploy_dir(self):
        """Not found in the table (registration removed / not built by recruit): use the deploy dir's name, not `.aaio`."""
        self.assertEqual(self.recruit("boss").returncode, 0)
        self.assertEqual(self.recruit("w1", "--role", "worker", "--group", "boss").returncode, 0)
        inst = self.tmp / "w1" / ".aaio"
        table = self.tmp / "boss" / ".aaio" / "registry.toml"
        table.write_text("scan = false\n", encoding="utf-8")            # wipe w1's registration
        r = subprocess.run([sys.executable, str(inst / "ops.py"), "attention", "--json"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["name"], "w1")

    def test_roster_separates_messages_that_will_not_wake(self):
        """`budget: 0` messages do not wake it: reported separately from ordinary unread ones. No conversation yet: context 0 (like the observer)."""
        self.assertEqual(self.recruit("boss").returncode, 0)
        inbox = self.tmp / "boss" / ".aaio" / "inbox"
        (inbox / "0001.md").write_text("to: boss\n\nordinary\n", encoding="utf-8")
        (inbox / "0002.md").write_text("to: boss\nbudget: 0\n\nFYI\n", encoding="utf-8")
        (inbox / "0003.md").write_text("to: boss\nbudget: 0\nstopped: 2026-10-12 01:00\n\nstopped one\n", encoding="utf-8")
        line = self.roster_of("boss").splitlines()[0]
        self.assertTrue(line.endswith("· inbox 3 (2 will not wake) · context 0"), line)
        data = json.loads(self.roster_of("boss", "--json"))["entries"][0]
        self.assertEqual((data["inbox"], data["inbox_silent"], data["context_tokens"]), (3, 2, 0))

    def roster_of(self, name, *args):
        r = subprocess.run([sys.executable, str(self.tmp / name / ".aaio" / "roster.py"), *args],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_roster_has_a_block_for_the_manager(self):
        """The second part is explicitly for managers: is watch running, the scan of this group and the level above."""
        self.assertEqual(self.recruit("boss").returncode, 0)
        self.assertEqual(self.recruit("a", "--role", "worker", "--group", "boss").returncode, 0)
        for who in ("boss", "a"):                          # everyone gets this part, with a title saying whom it is for
            out = self.roster_of(who)
            lines = out.splitlines()
            self.assertEqual(len(lines), 3, out)           # one line each for two + one switch line: nothing else
            self.assertTrue(lines[0].startswith("◆ boss"), out)
            self.assertTrue(lines[1].startswith("· a"), out)
            # New group tables are off by default; the level above follows the root table, not pinned here
            self.assertRegex(lines[2], r"^for manager: watch not running · group scan off · upper scan (on|off)$")
        table = self.tmp / "boss" / ".aaio" / "registry.toml"
        table.write_text(table.read_text(encoding="utf-8").replace("scan = false", "scan = true"),
                         encoding="utf-8")
        self.assertIn("group scan on", self.roster_of("boss"))

    def test_roster_json_carries_wake_info(self):
        self.assertEqual(self.recruit("boss").returncode, 0)
        data = json.loads(self.roster_of("boss", "--json"))
        self.assertEqual(data["wake"]["watch"], {"running": False, "pid": None})
        self.assertIs(data["wake"]["scan"], False)
        self.assertIn("upper_scan", data["wake"])

    def test_roster_does_not_trust_a_stale_running_state(self):
        """The file says running but the process is gone (shutdown / killed): show "interrupted", not "running"."""
        self.assertEqual(self.recruit("boss").returncode, 0)
        inst = self.tmp / "boss" / ".aaio"
        (inst / "local" / "status.json").write_text(
            json.dumps({"state": "request", "ts": time.time()}), encoding="utf-8")
        out = self.roster_of("boss")
        self.assertIn("interrupted", out)
        self.assertNotIn("running", out.splitlines()[0])
        # A process really exists (its command line names this instance): say running, as it is
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(inst)])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        (inst / "local" / "run.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        self.assertIn("◆ boss (manager, you) running", self.roster_of("boss"))


class Upgrade(unittest.TestCase):
    """`recruit.py --upgrade`: replace the whole script set; the identity file is not changed for it: a `.new` + a non-waking notice."""
    recruit = IdentityAndRoster.recruit            # borrow that setup (the real registry.py, the same home)
    roster_of = IdentityAndRoster.roster_of

    def setUp(self):
        IdentityAndRoster.setUp(self)
        self.assertEqual(self.recruit("boss").returncode, 0)
        self.assertEqual(self.recruit("w1", "--role", "worker", "--group", "boss").returncode, 0)
        self.inst = self.tmp / "w1" / ".aaio"
        self.fresh = {rel: (self.inst / rel).read_text(encoding="utf-8")
                      for rel in ("runtime/run.py", "runtime/deliver.py", "adapter/run.py", "roster.py", "ops.py")}

    def upgrade(self, *args):
        return subprocess.run([sys.executable, str(RECRUIT), "--upgrade", *args, "--home", str(self.home)],
                              capture_output=True, text=True)

    def make_old(self):
        """Make it "old": scripts changed, an old file no longer in the list, old wording in section 2 of the identity, its own things in section 3."""
        (self.inst / "runtime" / "run.py").write_text("#!/usr/bin/env python3\n# old version\n", encoding="utf-8")
        (self.inst / "roster.py").write_text("# old roster\n", encoding="utf-8")
        (self.inst / "adapter" / "old_helper.py").write_text("# existed before, no longer in the list\n", encoding="utf-8")
        identity = self.inst / "IDENTITY.md"
        text = identity.read_text(encoding="utf-8")
        cut = text.index("\n# 3. ")
        self.old_identity = (text[:cut].replace("## Receiving and sending messages", "## Receiving and sending messages (old wording)")
                             + text[cut:] + "- `.aaio/notes.md` : my own notes on project rules.\n")
        identity.write_text(self.old_identity, encoding="utf-8")
        (self.inst / "HANDOFF.md").write_text("At step 3, waiting for boss.\n", encoding="utf-8")
        (self.inst / "inbox" / "read").rename(self.inst / "inbox" / "done")      # an old instance: this dir is still called done/
        (self.inst / "inbox" / "done" / "0001.md").write_text("to: w1\n\nold message\n", encoding="utf-8")
        self.key = (self.inst / "local" / "key").read_text(encoding="utf-8")

    def test_old_done_merges_into_an_existing_read(self):
        """Both dirs exist (an old conversation's habit created another done/): files are moved over, same names not overwritten."""
        read, done = self.inst / "inbox" / "read", self.inst / "inbox" / "done"
        read.mkdir(exist_ok=True)
        done.mkdir(exist_ok=True)
        (done / "0001.md").write_text("to: w1\n\nold message\n", encoding="utf-8")
        (read / "0001.md").write_text("already in the new dir\n", encoding="utf-8")
        (done / "0002.md").write_text("to: w1\n\nanother one\n", encoding="utf-8")
        self.assertEqual(self.upgrade(str(self.tmp / "w1")).returncode, 0)
        self.assertEqual((read / "0001.md").read_text(encoding="utf-8"), "already in the new dir\n")
        self.assertTrue((read / "0002.md").is_file())
        self.assertTrue((done / "0001.md").is_file())                          # same-named ones stay in the old dir, not lost

    def test_scripts_match_the_repo_and_the_rest_is_untouched(self):
        self.make_old()
        r = self.upgrade(str(self.tmp / "w1"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("w1: upgraded", r.stdout)
        for rel, text in self.fresh.items():                                   # scripts = what a freshly recruited one looks like
            self.assertEqual((self.inst / rel).read_text(encoding="utf-8"), text, rel)
        self.assertFalse((self.inst / "adapter" / "old_helper.py").exists())   # old files not in the list deleted
        self.assertEqual((self.inst / "IDENTITY.md").read_text(encoding="utf-8"), self.old_identity)   # not changed for it
        self.assertEqual((self.inst / "HANDOFF.md").read_text(encoding="utf-8"), "At step 3, waiting for boss.\n")
        self.assertEqual((self.inst / "local" / "key").read_text(encoding="utf-8"), self.key)
        self.assertTrue((self.inst / "inbox" / "read" / "0001.md").is_file())   # the old done/ renamed to read/ as a whole
        self.assertFalse((self.inst / "inbox" / "done").exists())
        self.assertIn("rename: inbox/done/ → inbox/read/", r.stdout)
        backups = list((self.inst / "local" / "upgrade-backup").glob("*/runtime/run.py"))
        self.assertEqual(len(backups), 1)
        self.assertIn("old version", backups[0].read_text(encoding="utf-8"))          # a copy of what was replaced is kept
        self.assertTrue(list((self.inst / "local" / "upgrade-backup").glob("*/adapter/old_helper.py")))

    def test_identity_goes_to_a_new_file_plus_a_silent_notice(self):
        self.make_old()
        self.assertEqual(self.upgrade(str(self.tmp / "w1")).returncode, 0)
        new = (self.inst / "IDENTITY.md.new").read_text(encoding="utf-8")
        self.assertIn("- Name: w1", new)
        self.assertIn("- Role: worker", new)
        self.assertIn("- Group: boss", new)
        self.assertIn(self.key.strip()[:-4], new)                              # still the masked form of its original startup token
        self.assertNotIn(self.key.strip(), new)
        self.assertIn("## Receiving and sending messages\n", new)                                    # section 2 is the current template's
        self.assertNotIn("my own notes on project rules", new)                             # section 3 is the template's; its own stays in the old file
        notice = (self.inst / "inbox" / "UPGRADE.md").read_text(encoding="utf-8")
        self.assertTrue(notice.startswith("from: @system\nbudget: 0\n"), notice[:40])
        self.assertIn("IDENTITY.md.new", notice)
        self.assertIn("diff .aaio/IDENTITY.md .aaio/IDENTITY.md.new", notice)   # what changed: one command, no section-by-section comparing
        self.assertNotIn("inbox/read", notice)                                           # read ones are archived automatically, the model no longer moves them
        line = [l for l in self.roster_of("boss").splitlines() if l.startswith("· w1")][0]
        self.assertIn("inbox 1 (1 will not wake)", line)                           # FYI only, no wake

    def test_up_to_date_instance_is_left_alone(self):
        r = self.upgrade(str(self.tmp / "w1"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("w1: up to date", r.stdout)
        self.assertFalse((self.inst / "IDENTITY.md.new").exists())
        self.assertFalse((self.inst / "inbox" / "UPGRADE.md").exists())
        self.assertFalse((self.inst / "local" / "upgrade-backup").exists())

    def test_check_changes_nothing(self):
        self.make_old()
        shutil.copy2(REPO / "instance" / "get_lock.py", self.home / "get_lock.py")
        before = {p: p.read_bytes() for p in self.tmp.rglob("*") if p.is_file()}
        r = self.upgrade(str(self.tmp / "w1"), "--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("w1: would upgrade", r.stdout)
        self.assertIn("replace: runtime/run.py", r.stdout)
        self.assertIn("delete: adapter/old_helper.py", r.stdout)
        after = {p: p.read_bytes() for p in self.tmp.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_upgrade_rolls_back_on_replace_failure(self):
        self.make_old()
        old_run = (self.inst / "runtime" / "run.py").read_text(encoding="utf-8")
        old_roster = (self.inst / "roster.py").read_text(encoding="utf-8")
        real_replace = recruit.os.replace

        def fail_on_roster(src, dst):
            if Path(dst) == self.inst / "roster.py":
                raise OSError("simulated upgrade write failure")
            return real_replace(src, dst)

        with mock.patch.object(recruit.os, "replace", side_effect=fail_on_roster):
            with self.assertRaisesRegex(OSError, "upgrade write failure"):
                recruit.upgrade_instance(self.inst, self.home, check=False)
        self.assertEqual((self.inst / "runtime" / "run.py").read_text(encoding="utf-8"), old_run)
        self.assertEqual((self.inst / "roster.py").read_text(encoding="utf-8"), old_roster)
        self.assertTrue((self.inst / "adapter" / "old_helper.py").is_file())

    def test_running_instance_is_skipped_and_reported(self):
        self.make_old()
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(self.inst)])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        (self.inst / "local" / "run.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        r = self.upgrade(str(self.tmp / "w1"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("w1: skipped — running", r.stdout)
        self.assertIn("old version", (self.inst / "runtime" / "run.py").read_text(encoding="utf-8"))

    def test_all_walks_the_whole_tree(self):
        self.make_old()
        (self.tmp / "boss" / ".aaio" / "ops.py").write_text("# old version\n", encoding="utf-8")
        r = self.upgrade("--all")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("boss: upgraded", r.stdout)
        self.assertIn("w1: upgraded", r.stdout)
        self.assertEqual((self.tmp / "boss" / ".aaio" / "ops.py").read_text(encoding="utf-8"), self.fresh["ops.py"])
        self.assertEqual(self.upgrade("--all").stdout.count("up to date"), 2)     # run again: nothing to do
        self.assertTrue((self.tmp / "boss" / ".aaio" / "registry.toml").is_file())

    def test_misuse_is_rejected(self):
        self.assertEqual(self.upgrade("--all", str(self.tmp / "w1")).returncode, 2)
        self.assertEqual(self.upgrade(str(self.tmp / "w1"), "--adapter", "claude").returncode, 2)
        r = subprocess.run([sys.executable, str(RECRUIT), str(self.tmp / "x"), "--check", "--home", str(self.home)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


class Switch(unittest.TestCase):
    recruit = IdentityAndRoster.recruit

    def setUp(self):
        IdentityAndRoster.setUp(self)
        self.cfg = self.home / "config.toml"
        self.cfg.write_text('[config1]\nadapter = "claude"\n\n[config2]\nadapter = "codex"\n'
                            '\n[config3]\nadapter = "claude"\n\n[config4]\nmodel = "generic old block"\n', encoding="utf-8")
        r = self.recruit("solo", "--adapter", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.target = self.tmp / "solo"
        self.inst = self.target / ".aaio"
        self.local = self.inst / "local"

    def switch(self, *args):
        return subprocess.run([sys.executable, str(RECRUIT), "--switch", str(self.target), *args],
                              capture_output=True, text=True)

    def snapshot(self):
        return {p: p.read_bytes() for p in self.tmp.rglob("*") if p.is_file()}

    def test_check_is_read_only_even_without_instance_lock(self):
        before = self.snapshot()
        r = self.switch("--adapter", "codex", "--check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("claude [config1] → codex [config2]", r.stdout)
        self.assertEqual(before, self.snapshot())

    def test_switch_updates_driver_and_pointers_but_keeps_instance(self):
        kept = [self.home / "registry.toml", self.inst / "registry.toml", self.inst / "IDENTITY.md",
                self.inst / "HANDOFF.md", self.local / "key", self.inst / "inbox" / "pending.md",
                self.local / "events.db", self.local / "session", self.local / "claude.session"]
        for p in kept[-4:]:
            p.write_text(f"old content {p.name}\n", encoding="utf-8")
        before = {p: p.read_bytes() for p in kept}
        for name in ("hold", "quota.json", "reported"):
            (self.local / name).write_text("old state\n", encoding="utf-8")
        r = self.switch("--adapter", "codex")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.local / "adapter").read_text().strip(), "codex")
        self.assertEqual((self.local / "config").read_text().strip(), "config2")
        self.assertTrue((self.inst / "runtime" / "inbox_read_evidence.py").is_file())
        self.assertFalse((self.inst / "adapter" / "assemble.py").exists())
        self.assertIn("codex exec", (self.inst / "adapter" / "run.py").read_text())
        self.assertEqual(before, {p: p.read_bytes() for p in kept})
        ticket = json.loads((self.local / "adapter-switch").read_text())
        self.assertEqual(ticket["session"], "old content session")
        self.assertTrue(all(not (self.local / n).exists() for n in ("hold", "quota.json", "reported")))
        backup, = (self.local / "upgrade-backup").iterdir()
        self.assertEqual((backup / "local" / "config").read_text().strip(), "config1")
        self.assertEqual((backup / "local" / "adapter").read_text().strip(), "claude")
        self.assertIn("claude", (backup / "adapter" / "run.py").read_text())
        self.assertTrue((backup / "local" / "hold").is_file())

    def test_same_adapter_config_only_and_noop(self):
        r = self.switch("--config", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.local / "adapter").read_text().strip(), "claude")
        self.assertEqual((self.local / "config").read_text().strip(), "config3")
        before = self.snapshot()
        r = self.switch("--adapter", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("left alone", r.stdout)
        self.assertEqual(before, self.snapshot())

    def test_ambiguous_missing_and_mismatch_blocks(self):
        with self.cfg.open("a", encoding="utf-8") as f:
            f.write('\n[config5]\nadapter = "codex"\n')
        for args, message in [(('--adapter', 'codex'), '--config'), (('--adapter', 'pi'), '--config'),
                              (('--adapter', 'codex', '--config', '1'), 'claude'),
                              (('--config', '23'), 'config23')]:
            with self.subTest(args=args):
                r = self.switch(*args)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(message, r.stderr)
        self.assertEqual((self.local / "adapter").read_text().strip(), "claude")
        self.assertFalse((self.local / "adapter-switch").exists())
        r = self.switch("--adapter", "codex", "--config", "4")   # an explicitly named unmarked old block can be used
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_running_instance_and_pending_cleanup_are_refused(self):
        with (self.local / "lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for check in ([], ["--check"]):
                r = self.switch("--adapter", "codex", *check)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("instance lock", r.stderr)
        abort = self.local / "old.abort"
        abort.write_text("{}")
        r = self.switch("--adapter", "codex")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("cleanup", r.stderr)
        self.assertTrue(abort.exists())
        self.assertEqual((self.local / "adapter").read_text().strip(), "claude")

    def test_failed_replace_rolls_back_live_files(self):
        rel = Path("local") / "adapter"
        old = (self.inst / rel).read_text()
        replace = recruit.os.replace

        def fail_only_config(source, dest):
            if dest == self.local / "config":
                raise OSError("simulated config write failure")
            return replace(source, dest)

        with mock.patch.object(recruit.os, "replace", side_effect=fail_only_config):
            with self.assertRaisesRegex(OSError, "write failure"):
                recruit.apply_switch(self.inst, {rel: "codex\n", Path("local") / "config": "config2\n"}, [])
        self.assertEqual((self.inst / rel).read_text(), old)
        self.assertEqual((self.local / "config").read_text().strip(), "config1")

    def test_bad_combinations_exit_with_usage(self):
        for args in ((), ("--adapter", "codex", "--all"), ("--adapter", "codex", "--upgrade"),
                     ("--config", "3", "--name", "x"), ("--config", "3", "--remove")):
            with self.subTest(args=args):
                self.assertEqual(self.switch(*args).returncode, 2)


class GlobalUniqueNames(unittest.TestCase):
    """instance names unique in the whole tree: recruit.py and registry.py add both guard against duplicates and block invalid names."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "registry.toml").write_text("# top-level table\n", encoding="utf-8")

    def recruit(self, dirname, name, *args):
        return subprocess.run(
            [sys.executable, str(RECRUIT), str(self.tmp / dirname), "--name", name,
             "--home", str(self.home), *args], capture_output=True, text=True)

    def test_recruit_rejects_cross_group_duplicate_name(self):
        self.assertEqual(self.recruit("g1", "g1").returncode, 0)
        self.assertEqual(self.recruit("g2", "g2").returncode, 0)
        self.assertEqual(self.recruit("w1", "worker1", "--role", "worker", "--group", "g1").returncode, 0)
        r = self.recruit("w2", "worker1", "--role", "worker", "--group", "g2")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("names must be unique", r.stderr)
        self.assertFalse((self.tmp / "w2" / ".aaio").exists())   # a failure leaves no half-built dir

    def test_recruit_rejects_invalid_names(self):
        for bad in ("a/b", ".", "..", "@bot", "user", "system", "a b"):
            with self.subTest(name=bad):
                r = self.recruit("bad", bad)
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse((self.tmp / "bad" / ".aaio").exists())

    def test_registry_add_rejects_cross_group_duplicate_and_invalid(self):
        self.assertEqual(self.recruit("g1", "g1").returncode, 0)
        self.assertEqual(self.recruit("g2", "g2").returncode, 0)
        self.assertEqual(self.recruit("w1", "worker1", "--role", "worker", "--group", "g1").returncode, 0)
        g2_table = self.tmp / "g2" / ".aaio" / "registry.toml"
        r = subprocess.run(
            [sys.executable, str(REPO / "instance" / "registry.py"), str(g2_table),
             "add", "worker1", str(self.tmp / "fake" / ".aaio"), "--role", "worker"],
            capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("the registry tree already has an instance named worker1", r.stderr)
        r2 = subprocess.run(
            [sys.executable, str(REPO / "instance" / "registry.py"), str(g2_table),
             "add", "bad/name", str(self.tmp / "fake" / ".aaio"), "--role", "worker"],
            capture_output=True, text=True)
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("must not contain", r2.stderr)


if __name__ == "__main__":
    unittest.main()
