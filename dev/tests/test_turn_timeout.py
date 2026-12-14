#!/usr/bin/env python3
"""test_turn_timeout.py: ③'s timeout is per instance: `turn_timeout_minutes` in the global config block chosen
by the `local/config` pointer; missing / bad / default all fall back to 60 minutes.

Needs Python 3.11+ (`tomllib`): `python3.11 -m unittest discover -s tests`.
"""
import importlib.util
import shutil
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


def load_step():
    spec = importlib.util.spec_from_file_location("driver_under_test_tt", REPO / "instance" / "runtime" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STEP = load_step()
DEFAULT = STEP.DEFAULT_TURN_MINUTES * 60


class TurnSeconds(unittest.TestCase):
    """The timeout (seconds) before ③ starts the adapter is set by the global block the instance chose."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.inst = self.tmp / "inst"
        (self.inst / "local").mkdir(parents=True)
        (self.inst / "local" / "home").write_text(str(self.home) + "\n", encoding="utf-8")

    def set_blocks(self, text: str) -> None:
        (self.home / "config.toml").write_text(text, encoding="utf-8")

    def point(self, name: str) -> None:
        (self.inst / "local" / "config").write_text(name + "\n", encoding="utf-8")

    def test_reads_the_pointed_block(self):
        self.set_blocks("[config1]\nturn_timeout_minutes = 120\n\n[config2]\nturn_timeout_minutes = 2\n")
        self.point("config2")
        self.assertEqual(STEP.turn_seconds(self.inst), 120)

    def test_fractional_minutes(self):
        self.set_blocks("[config1]\nturn_timeout_minutes = 0.05\n")
        self.point("config1")
        self.assertEqual(STEP.turn_seconds(self.inst), 3)

    def test_no_pointer_uses_first_block(self):
        # No pointer → the first block; blocks in file order (config2 first)
        self.set_blocks("[config2]\nturn_timeout_minutes = 5\n\n[config1]\nturn_timeout_minutes = 7\n")
        self.assertEqual(STEP.turn_seconds(self.inst), 300)

    def test_missing_key_is_default(self):
        self.set_blocks('[config1]\nmodel = "x"\n')
        self.point("config1")
        self.assertEqual(STEP.turn_seconds(self.inst), DEFAULT)

    def test_broken_value_is_default(self):
        for bad in ('"soon"', "-3", "0", "true"):
            self.set_blocks(f"[config1]\nturn_timeout_minutes = {bad}\n")
            self.point("config1")
            self.assertEqual(STEP.turn_seconds(self.inst), DEFAULT, bad)

    def test_capped(self):
        self.set_blocks("[config1]\nturn_timeout_minutes = 999999\n")
        self.point("config1")
        self.assertEqual(STEP.turn_seconds(self.inst), STEP.MAX_TURN_MINUTES * 60)

    def test_pointer_to_missing_block_is_default(self):
        self.set_blocks("[config1]\nturn_timeout_minutes = 3\n")
        self.point("config9")            # points at a missing block → empty block → default (same as the adapter side's choice)
        self.assertEqual(STEP.turn_seconds(self.inst), DEFAULT)

    def test_no_home_or_broken_toml_is_default(self):
        (self.inst / "local" / "home").unlink()
        self.assertEqual(STEP.turn_seconds(self.inst), DEFAULT)
        (self.inst / "local" / "home").write_text(str(self.home) + "\n", encoding="utf-8")
        self.set_blocks("this is not TOML ][")
        self.assertEqual(STEP.turn_seconds(self.inst), DEFAULT)


if __name__ == "__main__":
    unittest.main()
