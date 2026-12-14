"""`deliver.py`'s addressing: how `to:` lands on a recipient dir.

This came from a real run: **a group = a manager + its workers**, and the manager is not in its own table, yet a worker replying with
`to: <its name>` must still be delivered: a manager assigning work naturally says "reply to me", and a worker doing so got stuck. Now
when a single-part relative name is not in the table, "the manager of my level itself" is checked too: the same recipient as `to: .`.
"""
import os
import shutil
import subprocess
import sys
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
sys.path.insert(0, str(REPO / "instance" / "runtime"))

import deliver  # noqa: E402


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def entry(name: str, path: Path) -> str:
    return f'[[instance]]\nname = "{name}"\npath = "{path}"\ndescription = ""\n\n'


class Address(unittest.TestCase):
    """A minimal tree: boss in the root table, a and b in boss's table."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.boss = self.tmp / "boss" / ".aaio"
        self.a = self.tmp / "a" / ".aaio"
        self.b = self.tmp / "b" / ".aaio"
        for inst in (self.boss, self.a, self.b):
            write(inst / "IDENTITY.md", "identity\n")
        write(self.home / "registry.toml", entry("boss", self.boss))
        write(self.boss / "registry.toml", entry("a", self.a) + entry("b", self.b))
        write(self.boss / "local" / "manager", f"{self.home}\n")
        for inst in (self.a, self.b):
            write(inst / "local" / "home", f"{self.home}\n")
            write(inst / "local" / "manager", f"{self.boss}\n")

    def resolve(self, inst: Path, to: str):
        return deliver.resolve(inst, self.home, to)

    def test_worker_reaches_its_manager_by_name(self):
        target, why = self.resolve(self.a, "boss")
        self.assertEqual(target, self.boss, why)          # the name is delivered (it used to report "not in the table")

    def test_dot_is_the_same_person(self):
        self.assertEqual(self.resolve(self.a, ".")[0], self.boss)

    def test_worker_reaches_a_peer(self):
        self.assertEqual(self.resolve(self.a, "b")[0], self.b)

    def test_absolute_still_from_the_root(self):
        self.assertEqual(self.resolve(self.a, "/boss")[0], self.boss)

    def test_manager_reaches_its_hands(self):
        self.assertEqual(self.resolve(self.boss, "a")[0], self.a)

    def test_manager_reaches_itself_by_name(self):
        self.assertEqual(self.resolve(self.boss, "boss")[0], self.boss)   # the group includes itself too

    def test_unknown_name_still_refused(self):
        target, why = self.resolve(self.a, "nobody-here")
        self.assertIsNone(target)
        self.assertIn("nobody-here", why)

    def test_bare_dotdot_is_not_a_recipient(self):
        target, why = self.resolve(self.a, "..")
        self.assertIsNone(target)
        self.assertIn("only reaches a table", why)

    def test_reserved_senders_still_refused(self):
        for who in ("@user", "user", "system"):
            target, why = self.resolve(self.a, who)
            self.assertIsNone(target, who)
            self.assertIn("not instances", why)

    def test_undeliverable_report_tells_how_to_fix(self):
        """The undeliverable report: says the original is still in outbox and that fixing to: redelivers it automatically."""
        write(self.a / "outbox" / "0001.md", "to: nobody-here\n\nbody\n")
        report = deliver.deliver(self.a)
        self.assertIsNotNone(report)
        self.assertIn("outbox/0001.md", report)
        self.assertIn("To fix", report)

    def test_bare_name_reaches_across_groups_and_parent(self):
        """single-part bare names are looked up in the whole tree: instances in other groups, and nested sub-managers to their parent manager, can all just write the name."""
        sub = self.tmp / "sub" / ".aaio"
        other = self.tmp / "other" / ".aaio"
        other_w = self.tmp / "other_w" / ".aaio"
        for inst in (sub, other, other_w):
            write(inst / "IDENTITY.md", "identity\n")
        write(self.home / "registry.toml", entry("boss", self.boss) + entry("other", other))
        write(self.boss / "registry.toml", entry("a", self.a) + entry("b", self.b) + entry("sub", sub))
        write(sub / "registry.toml", "")
        write(other / "registry.toml", entry("other_w", other_w))
        write(sub / "local" / "manager", f"{self.boss}\n")
        write(other / "local" / "manager", f"{self.home}\n")
        write(other_w / "local" / "manager", f"{other}\n")
        self.assertEqual(self.resolve(sub, "boss")[0], self.boss)
        self.assertEqual(self.resolve(self.a, "other_w")[0], other_w)
        self.assertEqual(self.resolve(other_w, "a")[0], self.a)

    def test_duplicate_name_in_tree_refused_with_paths(self):
        """Delivery-side duplicate guard: when a hand-edited registry has the same name in two groups, bare names are refused with the paths listed; absolute paths still disambiguate."""
        other = self.tmp / "other" / ".aaio"
        dup = self.tmp / "dup" / ".aaio"
        for inst in (other, dup):
            write(inst / "IDENTITY.md", "identity\n")
        write(self.home / "registry.toml", entry("boss", self.boss) + entry("other", other))
        write(other / "registry.toml", entry("a", dup))
        target, why = self.resolve(self.b, "a")
        self.assertIsNone(target)
        self.assertIn("/boss/a", why)
        self.assertIn("/other/a", why)
        self.assertEqual(self.resolve(self.b, "/other/a")[0], dup)

    def test_duplicate_name_in_same_table_refused(self):
        """when one table is hand-edited into duplicates, path forms are refused too."""
        dup = self.tmp / "dup" / ".aaio"
        write(dup / "IDENTITY.md", "identity\n")
        write(self.boss / "registry.toml", entry("a", self.a) + entry("a", dup))
        target, why = self.resolve(self.b, "/boss/a")
        self.assertIsNone(target)
        self.assertIn("duplicates", why)


class After(Address):
    """Timed delivery: `after: <minutes>`: delivered only once the file is that many minutes old; ones not yet due stay in outbox."""

    def setUp(self):
        super().setUp()
        for inst in (self.boss, self.a, self.b):
            for d in ("inbox", "outbox", "sent"):
                (inst / d).mkdir(parents=True, exist_ok=True)
        write(self.a / "local" / "budget", "3\n")
        os.environ["AAIO_TEST_NO_POKE"] = "1"
        self.addCleanup(os.environ.pop, "AAIO_TEST_NO_POKE", None)

    def age(self, path: Path, minutes: float) -> None:
        then = time.time() - minutes * 60
        os.utime(path, (then, then))

    def inbox(self, inst: Path) -> list:
        return sorted(p.name for p in (inst / "inbox").iterdir() if p.is_file())

    def test_not_due_stays_in_outbox_quietly(self):
        write(self.a / "outbox" / "later.md", "to: a\nafter: 30\n\nCome back and check progress.\n")
        self.age(self.a / "outbox" / "later.md", 29)
        self.assertIsNone(deliver.deliver(self.a))                  # not undeliverable, not reported
        self.assertTrue((self.a / "outbox" / "later.md").is_file())
        self.assertEqual(self.inbox(self.a), [])

    def test_due_goes_out_like_any_message(self):
        write(self.a / "outbox" / "later.md", "to: a\nafter: 30\n\nCome back and check progress.\n")
        self.age(self.a / "outbox" / "later.md", 31)
        self.assertIsNone(deliver.deliver(self.a))
        self.assertFalse((self.a / "outbox" / "later.md").exists())
        (name,) = self.inbox(self.a)                                # to itself: into its own inbox
        text = (self.a / "inbox" / name).read_text(encoding="utf-8")
        self.assertIn("budget: 2", text)                            # budget deducted as usual (3 this turn, the 1st)
        self.assertIn("Come back and check progress.", text)

    def test_a_waiting_one_does_not_use_up_a_hop(self):
        """Ones not yet due do not count as "the k-th sent this turn": the next one is still the 1st."""
        write(self.a / "outbox" / "1-later.md", "to: a\nafter: 30\n\nlater\n")
        write(self.a / "outbox" / "2-now.md", "to: b\n\nnow\n")
        self.assertIsNone(deliver.deliver(self.a))
        (name,) = self.inbox(self.b)
        self.assertIn("budget: 2", (self.b / "inbox" / name).read_text(encoding="utf-8"))

    def test_bad_value_is_reported_once_and_kept(self):
        write(self.a / "outbox" / "x.md", "to: a\nafter: half-an-hour\n\nbody\n")
        report = deliver.deliver(self.a)
        self.assertIn("after:", report)
        self.assertIn("whole minutes", report)
        self.assertTrue((self.a / "outbox" / "x.md").is_file())
        self.assertIsNone(deliver.deliver(self.a))                  # the same file is reported only once

    def test_wrong_recipient_is_reported_right_away(self):
        write(self.a / "outbox" / "x.md", "to: nobody-here\nafter: 30\n\nbody\n")
        self.assertIn("nobody-here", deliver.deliver(self.a))          # found without waiting until due

    def test_zeroed_by_stop_still_arrives_but_wakes_nobody(self):
        write(self.a / "outbox" / "later.md", "to: a\nbudget: 0\nafter: 30\n\nbody\n")
        self.age(self.a / "outbox" / "later.md", 31)
        deliver.deliver(self.a)
        (name,) = self.inbox(self.a)
        self.assertIn("budget: 0", (self.a / "inbox" / name).read_text(encoding="utf-8"))

    # ── budget can only be lowered ──

    def sent_budget(self, inst: Path) -> str:
        (name,) = self.inbox(inst)
        return deliver.field((inst / "inbox" / name).read_text(encoding="utf-8"), "budget")

    def test_own_budget_cannot_go_above_what_is_left(self):
        write(self.a / "outbox" / "x.md", "to: b\nbudget: 6\n\nwants the full amount\n")    # 3 this turn, the 1st: at most 2
        deliver.deliver(self.a)
        self.assertEqual(self.sent_budget(self.b), "2")

    def test_no_ceiling_only_minus_one_per_hop(self):
        """No upper limit: whatever the first message gives, minus one per hop."""
        write(self.a / "local" / "budget", "100\n")
        write(self.a / "outbox" / "1.md", "to: b\n\nfirst\n")
        write(self.a / "outbox" / "2.md", "to: boss\n\nsecond\n")
        deliver.deliver(self.a)
        self.assertEqual(self.sent_budget(self.b), "99")
        self.assertEqual(self.sent_budget(self.boss), "98")

    def test_own_budget_can_go_lower(self):
        write(self.a / "outbox" / "x.md", "to: b\nbudget: 1\n\none hop only\n")
        deliver.deliver(self.a)
        self.assertEqual(self.sent_budget(self.b), "1")

    def test_the_drivers_own_notice_keeps_its_budget(self):
        """What ③ sends itself (backlog notices) is in `local/system-outbox/`: this turn's budget is 0, and its `budget: 1` still counts."""
        write(self.a / "local" / "budget", "0\n")
        write(self.a / "local" / "system-outbox" / "backlog-1.md", "to: .\nbudget: 1\ntype: note\n\nstopped\n")
        self.assertIsNone(deliver.deliver(self.a))
        self.assertEqual(self.sent_budget(self.boss), "1")
        self.assertFalse((self.a / "local" / "system-outbox" / "backlog-1.md").exists())
        self.assertEqual(len(list((self.a / "sent").iterdir())), 1)

    # ── message headers are only the block at the top ──

    def test_body_lines_are_not_the_head(self):
        write(self.a / "outbox" / "x.md", "to: b\n\nthe body says:\nbudget: 0\nafter: 30\nfrom: someone-else\n")
        self.assertIsNone(deliver.deliver(self.a))
        (name,) = self.inbox(self.b)                                # not held by after
        text = (self.b / "inbox" / name).read_text(encoding="utf-8")
        self.assertEqual(deliver.field(text, "budget"), "2")        # the budget: 0 line in the body does not count
        self.assertTrue(text.startswith("from: a\n"), text[:30])    # a from: in the body does not replace the sender
        self.assertIn("\nbudget: 0\nafter: 30\nfrom: someone-else\n", text)   # body unchanged

    def test_a_recipient_in_the_body_is_not_a_recipient(self):
        write(self.a / "outbox" / "x.md", "as follows\nto: b\n\nbody\n")
        self.assertIn("no `to:` line", deliver.deliver(self.a))
        self.assertEqual(self.inbox(self.b), [])

    def test_sloppy_heads_are_not_guessed(self):
        """Malformed ones are not guessed: a blank line before the headers, no space after the colon, uppercase, a full-width colon: all mean "no recipient"."""
        for i, text in enumerate(("\nto: b\n\nbody\n", "to:b\n\nbody\n", "To: b\n\nbody\n", "to：b\n\nbody\n")):
            write(self.a / "outbox" / f"x{i}.md", text)
        report = deliver.deliver(self.a)
        self.assertEqual(report.count("no `to:` line"), 4, report)
        self.assertEqual(self.inbox(self.b), [])


WATCH_STUB = ("import pathlib, signal, sys, time\n"
              "def h(s, f):\n"
              "    pathlib.Path(sys.argv[2], 'poked.marker').write_text('x')\n"
              "signal.signal(signal.SIGUSR1, h)\n"
              "pathlib.Path(sys.argv[2], 'ready.marker').write_text('x')\n"
              "time.sleep(30)\n")


class Attach(After):
    """Attachments: `attach: <path>`: copied at delivery into the recipient's `inbox/files/<message name>/`, the header rewritten to the absolute path there."""

    def setUp(self):
        super().setUp()
        self.work = self.tmp / "a"                                   # a's working dir (the level above `.aaio`)
        write(self.work / "out" / "plot.png", "PNG")
        write(self.work / "data" / "report 2026.pdf", "PDF")

    def only_message(self, inst: Path) -> Path:
        names = self.inbox(inst)
        self.assertEqual(len(names), 1, names)
        return inst / "inbox" / names[0]

    def test_copies_and_rewrites(self):
        write(self.a / "outbox" / "m.md",
              f"to: b\nattach: out/plot.png\nattach: {self.work}/data/report 2026.pdf\n\nsee the picture.\nattach: not counted in the body\n")
        self.assertIsNone(deliver.deliver(self.a))
        msg = self.only_message(self.b)
        text = msg.read_text(encoding="utf-8")
        where = (self.b / "inbox" / "files" / msg.stem).resolve()
        self.assertIn(f"attach: {where}/plot.png\n", text)
        self.assertIn(f"attach: {where}/report 2026.pdf\n", text)
        self.assertIn("attach: not counted in the body", text)                # body untouched
        self.assertEqual((where / "plot.png").read_text(), "PNG")
        self.assertEqual((where / "report 2026.pdf").read_text(), "PDF")
        sent = (self.a / "sent" / msg.name).read_text(encoding="utf-8")
        self.assertIn("attach: out/plot.png", sent)                 # the original keeps the sender-side path
        self.assertEqual([p.name for p in (self.b / "inbox" / "files").iterdir()], [msg.stem])   # no temp dir left

    def test_same_name_gets_a_suffix(self):
        write(self.work / "x" / "plot.png", "PNG2")
        write(self.a / "outbox" / "m.md", "to: b\nattach: out/plot.png\nattach: x/plot.png\n\ntwo of them.\n")
        self.assertIsNone(deliver.deliver(self.a))
        msg = self.only_message(self.b)
        where = self.b / "inbox" / "files" / msg.stem
        self.assertEqual(sorted(p.name for p in where.iterdir()), ["plot-2.png", "plot.png"])
        self.assertEqual((where / "plot-2.png").read_text(), "PNG2")

    def test_missing_attachment_keeps_message_and_reports_once(self):
        write(self.a / "outbox" / "m.md", "to: b\nattach: out/nope.png\n\nsee the picture.\n")
        report = deliver.deliver(self.a)
        self.assertIn("out/nope.png", report or "")
        self.assertTrue((self.a / "outbox" / "m.md").is_file())
        self.assertEqual(self.inbox(self.b), [])
        self.assertFalse((self.b / "inbox" / "files").exists())
        self.assertIsNone(deliver.deliver(self.a))                  # the same file is reported only once
        write(self.work / "out" / "nope.png", "PNG")                 # attachment added: delivered as usual next time
        self.assertIsNone(deliver.deliver(self.a))
        self.only_message(self.b)

    def test_directory_and_too_big_are_refused(self):
        write(self.a / "outbox" / "d.md", "to: b\nattach: out\n\na dir.\n")
        self.assertIn("not a regular file", deliver.deliver(self.a) or "")
        big = self.work / "big.bin"
        with open(big, "wb") as f:
            f.truncate(deliver.ATTACH_MAX_BYTES + 1)
        write(self.a / "outbox" / "e.md", "to: b\nattach: big.bin\n\nbig.\n")
        self.assertIn("limit", deliver.deliver(self.a) or "")
        self.assertEqual(self.inbox(self.b), [])

    def test_no_attach_no_files_dir(self):
        write(self.a / "outbox" / "m.md", "to: b\n\nno attachments.\n")
        self.assertIsNone(deliver.deliver(self.a))
        self.only_message(self.b)
        self.assertFalse((self.b / "inbox" / "files").exists())

    def test_files_dir_is_not_a_message(self):
        write(self.a / "outbox" / "m.md", "to: b\nattach: out/plot.png\n\nsee the picture.\n")
        deliver.deliver(self.a)
        self.assertEqual(len(deliver.visible_files(self.b / "inbox")), 1)   # subdirs are not messages and do not wake

    def test_half_done_leftovers_are_replaced(self):
        write(self.a / "outbox" / "m.md", "to: b\nattach: out/plot.png\n\nsee the picture.\n")
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime((self.a / "outbox" / "m.md").stat().st_mtime))
        stem = f"{stamp}-a-m"
        write(self.b / "inbox" / "files" / f".{stem}.tmp" / "junk", "x")    # killed halfway through copying last time
        write(self.b / "inbox" / "files" / stem / "old.png", "old")           # or renamed but the message not written yet
        self.assertIsNone(deliver.deliver(self.a))
        where = self.b / "inbox" / "files" / stem
        self.assertEqual([p.name for p in where.iterdir()], ["plot.png"])
        self.assertFalse((self.b / "inbox" / "files" / f".{stem}.tmp").exists())


class PerRound(After):
    """Live delivery: several deliveries in one turn, "the k-th minus k" counted per turn; just-written ones are left alone."""

    def test_k_counts_across_calls(self):
        write(self.a / "local" / "budget", "5\n")
        write(self.a / "outbox" / "1.md", "to: b\n\nfirst\n")
        deliver.deliver(self.a)
        write(self.a / "outbox" / "2.md", "to: boss\n\nsecond, another call\n")
        deliver.deliver(self.a)
        self.assertEqual(self.sent_budget(self.b), "4")
        self.assertEqual(self.sent_budget(self.boss), "3")               # not counted from the 1st again
        self.assertEqual(deliver.debit(self.a, "nontest-next-id"), 2)

    def test_no_counter_means_first_of_round(self):
        (self.a / "local" / "budget-sent").unlink(missing_ok=True)
        write(self.a / "outbox" / "1.md", "to: b\n\nbody\n")
        deliver.deliver(self.a)
        self.assertEqual(self.sent_budget(self.b), "2")                 # 3 this turn, the 1st

    def test_young_file_is_left_alone(self):
        write(self.a / "outbox" / "x.md", "to: b\n\nstill writing\n")
        self.assertIsNone(deliver.deliver(self.a, min_age=3))
        self.assertTrue((self.a / "outbox" / "x.md").is_file())
        self.assertEqual(self.inbox(self.b), [])
        self.age(self.a / "outbox" / "x.md", 0.1)                      # written 6 seconds ago
        self.assertIsNone(deliver.deliver(self.a, min_age=3))
        self.assertEqual(self.sent_budget(self.b), "2")                 # the waiting pass does not count as one

    def test_young_file_is_not_reported_yet(self):
        """A wrong `to:` is also reported only once writing is finished: the model may be fixing it."""
        write(self.a / "outbox" / "x.md", "to: nobody-her\n\nbody\n")
        self.assertIsNone(deliver.deliver(self.a, min_age=3))
        self.age(self.a / "outbox" / "x.md", 0.1)
        self.assertIn("nobody-her", deliver.deliver(self.a, min_age=3))

    def test_min_age_from_stdin(self):
        write(self.a / "outbox" / "x.md", "to: b\n\nbody\n")
        script = str(REPO / "instance" / "runtime" / "deliver.py")
        out = subprocess.run([sys.executable, script, str(self.a)], input='{"min_age": 30}',
                             capture_output=True, text=True, check=True).stdout
        self.assertIn('"report": null', out)
        self.assertTrue((self.a / "outbox" / "x.md").is_file())
        subprocess.run([sys.executable, script, str(self.a)], input="",
                       capture_output=True, text=True, check=True)       # none given = deliver all
        self.assertFalse((self.a / "outbox" / "x.md").exists())


class WakesOnDeliver(unittest.TestCase):
    """On successful delivery, ask watch to scan at once: only for `budget > 0`, not for `budget: 0`;
    when watch is not running nothing can be nudged, and no error is raised."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.boss = self.tmp / "boss" / ".aaio"
        self.a = self.tmp / "a" / ".aaio"
        self.b = self.tmp / "b" / ".aaio"
        for inst in (self.boss, self.a, self.b):
            write(inst / "IDENTITY.md", "identity\n")
        write(self.home / "registry.toml", entry("boss", self.boss))
        write(self.boss / "registry.toml", entry("a", self.a) + entry("b", self.b))
        write(self.boss / "local" / "manager", f"{self.home}\n")
        (self.a / "sent").mkdir(parents=True, exist_ok=True)   # deliver moves delivered originals here
        for inst in (self.a, self.b):
            write(inst / "local" / "home", f"{self.home}\n")
            write(inst / "local" / "manager", f"{self.boss}\n")

    def start_watch(self) -> None:
        """Start a fake watch process (`watch.py` on its cmdline) that writes a mark into home on `SIGUSR1`."""
        proc = subprocess.Popen([sys.executable, "-c", WATCH_STUB, "watch.py", str(self.home)])
        self.addCleanup(proc.kill)
        write(self.home / "watch.pid", f"{proc.pid}\n")
        deadline = time.time() + 30     # wait until its signal handler is installed: by its own report, not a fixed sleep
        while not (self.home / "ready.marker").exists() and time.time() < deadline:   # (0.2 s is not enough on a busy machine,
            time.sleep(0.05)                                                           # and an early signal would simply kill it)

    def wait_marker(self) -> bool:
        for _ in range(50):
            if (self.home / "poked.marker").exists():
                return True
            time.sleep(0.1)
        return False

    def test_wakes_recipient_when_it_can(self):
        self.start_watch()
        write(self.a / "local" / "budget", "6\n")           # budget left this turn
        write(self.a / "outbox" / "0001.md", "to: b\n\nhello\n")
        report = deliver.deliver(self.a)
        self.assertIsNone(report, report)
        self.assertTrue(list((self.b / "inbox").glob("*.md")), "b should receive the message")
        self.assertTrue(self.wait_marker(), "after delivery watch should be asked to scan")

    def test_budget_zero_does_not_wake(self):
        self.start_watch()
        write(self.a / "local" / "budget", "6\n")
        write(self.a / "outbox" / "0001.md", "to: b\nbudget: 0\n\nFYI only\n")
        deliver.deliver(self.a)
        time.sleep(0.5)
        self.assertFalse((self.home / "poked.marker").exists(), "budget: 0 should not nudge")

    def test_missing_watch_is_harmless(self):
        write(self.a / "local" / "budget", "6\n")
        write(self.a / "outbox" / "0001.md", "to: b\n\nhello\n")
        report = deliver.deliver(self.a)                    # no watch running: must not raise
        self.assertIsNone(report, report)
        self.assertTrue(list((self.b / "inbox").glob("*.md")))


if __name__ == "__main__":
    unittest.main()
