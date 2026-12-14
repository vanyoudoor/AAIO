#!/usr/bin/env python3
"""test_get_lock.py: `get_lock.py`: the lock pool's allocation rules, reconciliation, reclaiming and write-back, reserved locks (from the config file). Needs 3.11+."""
import contextlib
import fcntl
import importlib.util
import io
import json
import shutil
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


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


G = load("get_lock_under_test", REPO / "instance" / "get_lock.py")
SLOTS = 7


class Base(unittest.TestCase):
    """A global dir (7 locks) + a top-level manager + one of its workers."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        (self.home / "slots").mkdir(parents=True)
        for i in range(SLOTS):
            (self.home / "slots" / f"{i}.lock").touch()
        self._fds = []
        self.addCleanup(self._drop_held)
        self.boss = self._top("boss")
        self.worker = self._child("w1", self.boss)

    def _drop_held(self):
        for f in self._fds:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                f.close()
            except OSError:
                pass

    def _top(self, name):
        """Top-level manager: a table in its own dir, its entry in the global table (so the group name is its name)."""
        inst = self.tmp / name / ".aaio"
        (inst / "local").mkdir(parents=True)
        (inst / "local" / "home").write_text(str(self.home), encoding="utf-8")
        (inst / "local" / "manager").write_text(str(self.home), encoding="utf-8")
        (inst / "registry.toml").write_text("", encoding="utf-8")
        table = self.home / "registry.toml"
        text = table.read_text(encoding="utf-8") if table.exists() else ""
        table.write_text(text + f'[[instance]]\nname = "{name}"\npath = "{inst.resolve()}"\n\n',
                         encoding="utf-8")
        return inst

    def _child(self, name, parent):
        inst = self.tmp / name / ".aaio"
        (inst / "local").mkdir(parents=True)
        (inst / "local" / "home").write_text(str(self.home), encoding="utf-8")
        (inst / "local" / "manager").write_text(str(parent), encoding="utf-8")
        table = parent / "registry.toml"                 # the worker's entry also goes into the parent table (so the instance name can be found)
        text = table.read_text(encoding="utf-8") if table.exists() else ""
        table.write_text(text + f'[[instance]]\nname = "{name}"\npath = "{inst.resolve()}"\n\n',
                         encoding="utf-8")
        return inst

    def locks(self):
        return G.Locks(self.home)

    def reserve(self, mapping):
        """Write the reserved-lock file (`slots/reserved.toml`)."""
        text = "".join(f'"{k}" = "{v}"\n' for k, v in mapping.items())
        (self.home / "slots" / "reserved.toml").write_text(text, encoding="utf-8")

    def hold(self, path):
        """Really hold a lock (same process: probing again fails, which means "someone holds it")."""
        f = open(path, "a+")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._fds.append(f)
        return f

    def take(self, locks, group):
        """Ask for a lock and really hold it. Returns `(lock file | None, reason)`."""
        pick, why = locks.grant(self.worker, group)
        if pick is not None:
            self.hold(pick)
        return pick, why


class GroupOf(Base):
    def test_child_belongs_to_its_manager(self):
        self.assertEqual(G.group_of(self.worker), "boss")

    def test_top_manager_is_its_own_group(self):
        self.assertEqual(G.group_of(self.boss), "boss")


class Rules(Base):
    def test_under_six_anyone_gets(self):
        locks = self.locks()
        for n in range(SLOTS - 1):                       # the first 6: given to old and new groups alike
            pick, why = self.take(locks, "A")
            self.assertIsNotNone(pick, f"lock {n + 1} should be given: {why}")

    def test_seventh_goes_to_a_new_group(self):
        locks = self.locks()
        for _ in range(SLOTS - 1):
            self.take(locks, "A")
        pick, why = self.take(locks, "B")                # B holds none right now = a new group
        self.assertIsNotNone(pick, why)

    def test_seventh_denied_to_a_group_that_holds(self):
        locks = self.locks()
        for _ in range(SLOTS - 1):
            self.take(locks, "A")
        pick, why = self.take(locks, "A")                # A already holds 6
        self.assertIsNone(pick)
        self.assertIn("only for groups holding no lock", why)

    def test_full_denies_everyone(self):
        locks = self.locks()
        for _ in range(SLOTS - 1):
            self.take(locks, "A")
        self.take(locks, "B")                            # the 7th
        self.assertIsNone(self.take(locks, "C")[0])      # not even for a new group
        self.assertIsNone(self.take(locks, "B")[0])
        self.assertIsNone(self.take(locks, "A")[0])

    def test_lock_held_outside_the_ledger_is_not_handed_out(self):
        """Someone holds a lock without going through the dispatcher: do not grant it, and leave no booking that cannot be granted."""
        locks = self.locks()
        self.hold(self.home / "slots" / "0.lock")
        pick, why = self.take(locks, "A")
        self.assertIsNotNone(pick, why)
        self.assertNotEqual(pick.name, "0.lock")

    def test_all_held_outside_the_ledger_means_no_room_and_no_trace(self):
        locks = self.locks()
        for i in range(SLOTS):
            self.hold(self.home / "slots" / f"{i}.lock")
        pick, why = locks.grant(self.worker, "A")
        self.assertIsNone(pick)
        self.assertEqual(locks._read_state(), {}, "nothing granted, nothing booked")

    def test_lock_held_outside_the_ledger_counts_as_used(self):
        locks = self.locks()
        self.hold(self.home / "slots" / "0.lock")        # an outsider holds 1
        for _ in range(SLOTS - 2):                       # A takes 5 more: 6 in total
            self.take(locks, "A")
        self.assertIsNone(self.take(locks, "A")[0], "the last lock only goes to groups holding none")
        self.assertIsNotNone(self.take(locks, "B")[0])

    def test_picks_a_different_file_each_time(self):
        locks = self.locks()
        names = [self.take(locks, "A")[0].name for _ in range(SLOTS - 1)]
        self.assertEqual(len(set(names)), SLOTS - 1)


class Reap(Base):
    """A booking whose holder is gone should be wiped; ones still held and just granted must not be."""

    def held_names(self, locks):
        state = locks._read_state()
        return locks._held(state, time.time())

    def test_no_holder_no_claim(self):
        locks = self.locks()
        locks._write_state({"0.lock": ("A", time.time() - 60)})
        self.assertNotIn("0.lock", self.held_names(locks))

    def test_live_holder_kept(self):
        locks = self.locks()
        self.hold(self.home / "slots" / "0.lock")
        locks._write_state({"0.lock": ("A", time.time() - 60)})
        self.assertIn("0.lock", self.held_names(locks))

    def test_fresh_grant_not_probed(self):
        locks = self.locks()
        locks._write_state({"0.lock": ("A", time.time())})   # just granted, not taken yet
        self.assertIn("0.lock", self.held_names(locks))

    def note(self, name, inst, at):
        """Like ③, write a line "who holds it" into the lock file."""
        (self.home / "slots" / name).write_text(f"A\tw1\t{inst}\t123\t{at}\n", encoding="utf-8")

    def test_fresh_grant_already_taken_and_returned_is_reclaimed(self):
        """Just granted, but the holder already took it (the line written after granting) and returned it: wiped without waiting for GRACE."""
        locks = self.locks()
        now = time.time()
        locks._write_state({"0.lock": ("A", now, str(self.worker))})
        self.note("0.lock", self.worker, f"{now + 0.01:.3f}")
        self.assertNotIn("0.lock", self.held_names(locks))

    def test_fresh_grant_taken_and_still_held_is_kept(self):
        locks = self.locks()
        now = time.time()
        locks._write_state({"0.lock": ("A", now, str(self.worker))})
        self.note("0.lock", self.worker, f"{now + 0.01:.3f}")
        self.hold(self.home / "slots" / "0.lock")
        self.assertIn("0.lock", self.held_names(locks))

    def test_fresh_grant_with_an_older_note_is_not_probed(self):
        """The line in the lock file is left from an earlier turn (older than the grant / old integer seconds): still counts as "about to take", not probed."""
        locks = self.locks()
        now = time.time()
        locks._write_state({"0.lock": ("A", now, str(self.worker))})
        self.note("0.lock", self.worker, str(int(now) - 5))
        self.assertIn("0.lock", self.held_names(locks))

    def test_fresh_grant_with_someone_elses_note_is_not_probed(self):
        locks = self.locks()
        now = time.time()
        locks._write_state({"0.lock": ("A", now, str(self.worker))})
        self.note("0.lock", self.boss, f"{now + 0.01:.3f}")
        self.assertIn("0.lock", self.held_names(locks))

    def test_missing_file_reclaimed(self):
        locks = self.locks()
        locks._write_state({"9.lock": ("A", time.time() - 60)})
        self.assertNotIn("9.lock", self.held_names(locks))

    def test_reclaimed_slot_can_be_handed_out_again(self):
        locks = self.locks()
        locks._write_state({f"{i}.lock": ("A", time.time() - 60) for i in range(SLOTS)})
        pick, why = self.take(locks, "B")                 # all reclaimed, B should get one
        self.assertIsNotNone(pick, why)


class Reconcile(Base):
    """Expired bookings must be **written back** to disk: granting, no slot, and snapshot all reconcile."""

    def snapshot_text(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            G.snapshot(self.home)
        return out.getvalue()

    def test_snapshot_writes_back_and_shows_only_facts(self):
        locks = self.locks()
        locks._write_state({"0.lock": ("boss", time.time() - 60)})    # the holder left long ago
        text = self.snapshot_text()
        self.assertEqual(locks._read_state(), {})                      # the books are reconciled
        self.assertNotIn("boss", text)                                 # no more mention of "who the books say"
        self.assertNotIn("reconcil", text)
        self.assertEqual(text.count("\tfree"), SLOTS)

    def test_snapshot_keeps_live_holder(self):
        locks = self.locks()
        pick, why = self.take(locks, "boss")
        self.assertIsNotNone(pick, why)
        text = self.snapshot_text()
        self.assertIn(pick.name, locks._read_state())
        self.assertEqual(text.count("\theld"), 1)

    def test_denied_grant_still_writes_back(self):
        locks = self.locks()
        for i in range(1, SLOTS):                                      # 1..6 really held
            self.hold(self.home / "slots" / f"{i}.lock")
        state = {f"{i}.lock": ("boss", time.time() - 60) for i in range(1, SLOTS)}
        state["0.lock"] = ("gone", time.time() - 60)                   # 0's holder is gone
        locks._write_state(state)
        pick, _why = locks.grant(self.worker, "boss")                  # the boss group already holds some: no last lock
        self.assertIsNone(pick)
        self.assertNotIn("0.lock", locks._read_state())                # no slot, but the expired booking was written back


class ReservedFile(Base):
    def test_no_file_means_nothing_reserved(self):
        self.assertEqual(self.locks().reserved(), {})

    def test_broken_file_is_ignored_and_reported(self):
        (self.home / "slots" / "reserved.toml").write_text('"6.lock" = group:B\n', encoding="utf-8")
        locks = self.locks()
        self.assertEqual(locks.reserved(), {})                         # unreadable = treat as none, never lock the locks up
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            G.snapshot(self.home)
        self.assertIn("cannot be read", out.getvalue())

    def test_unknown_lock_name_is_reported(self):
        self.reserve({"99.lock": "group:B"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            G.snapshot(self.home)
        self.assertIn("no such lock", out.getvalue())


class Reserved(Base):
    def test_other_groups_cannot_take_it(self):
        self.reserve({"6.lock": "group:B"})
        locks = self.locks()
        names = [self.take(locks, "A")[0] for _ in range(SLOTS)]
        taken = [p.name for p in names if p]
        self.assertEqual(len(taken), SLOTS - 1, taken)    # only 6 taken
        self.assertNotIn("6.lock", taken)

    def test_by_instance_name(self):
        self.reserve({"6.lock": "instance:w1"})
        self.assertEqual(G.table_name_of(self.worker), "w1")    # "only for whom" needs the instance name to be found
        locks = self.locks()
        mine, why = self.take(locks, "boss")                     # the worker is w1: it gets it
        self.assertEqual(mine.name, "6.lock", why)
        other = self._child("w2", self.boss)
        theirs, why2 = locks.grant(other, "boss")                # another instance in the same group: does not get this one
        self.assertIsNotNone(theirs, why2)
        self.assertNotEqual(theirs.name, "6.lock", why2)

    def test_named_group_prefers_it(self):
        self.reserve({"6.lock": "group:B"})
        locks = self.locks()
        pick, why = self.take(locks, "B")
        self.assertEqual(pick.name, "6.lock", why)


class ReservedFormat(Base):
    def test_bad_spec_is_ignored_not_locked(self):
        self.reserve({"6.lock": "w1"})                    # no prefix = a mistake: treated as absent
        pick, why = self.take(self.locks(), "A")
        self.assertIsNotNone(pick, why)                  # does not lock the locks up

    def test_snapshot_labels_group_or_instance(self):
        self.reserve({"6.lock": "group:librarians", "5.lock": "instance:main-researcher", "4.lock": "a-mistake"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            G.snapshot(self.home)
        text = out.getvalue()
        self.assertIn("only for group \"librarians\"", text)
        self.assertIn("only for instance \"main-researcher\"", text)
        self.assertIn("malformed", text)


class Cli(Base):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = G.main(["get_lock.py", *args])
        return code, out.getvalue(), err.getvalue()

    def test_prints_a_lock_path(self):
        code, out, _ = self.run_cli(str(self.worker))
        self.assertEqual(code, 0)
        data = json.loads(out)
        path = Path(data["lock"])
        self.assertEqual(data["group"], "boss")
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, self.home / "slots")

    def test_denied_when_full(self):
        locks = self.locks()
        for _ in range(SLOTS - 1):
            self.take(locks, "A")
        self.take(locks, "B")
        code, _, err = self.run_cli(str(self.worker))
        self.assertEqual(code, 1)
        self.assertIn("no slot", err)

    def test_no_slots_dir_explains(self):
        shutil.rmtree(self.home / "slots")
        code, _, err = self.run_cli(str(self.worker))
        self.assertEqual(code, 1)
        self.assertIn("init.py", err)


if __name__ == "__main__":
    unittest.main()
