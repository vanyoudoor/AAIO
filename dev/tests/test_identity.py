"""The identity file is split by role into two: the shared part must not drift, and both must explain "how to look at group members".

The benefit of splitting is that workers need not read the manager's job (the intent: isolation by identity file, not by tool set);
the cost is that the shared text is stored twice, so this guards "only the marked part may differ".
"""
import re
import unittest
from pathlib import Path

def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
ROLES = ("manager", "worker")
IDENTITY = {role: REPO / "instance" / "runtime" / f"IDENTITY.{role}.md" for role in ROLES}
ROLE_BLOCK = re.compile(r"<!-- role-specific: begin -->.*?<!-- role-specific: end -->", re.S)


def text_of(role: str) -> str:
    return IDENTITY[role].read_text(encoding="utf-8")


class IdentityTemplates(unittest.TestCase):
    """The two templates themselves."""

    def test_both_files_exist(self):
        for role in ROLES:
            self.assertTrue(IDENTITY[role].is_file(), IDENTITY[role])

    def test_single_identity_is_gone(self):
        """The old generic identity must not come back: the copy list now picks by role."""
        self.assertFalse((REPO / "instance" / "runtime" / "IDENTITY.md").exists())

    def test_common_part_identical(self):
        stripped = {role: ROLE_BLOCK.sub("", text_of(role)) for role in ROLES}
        self.assertEqual(stripped["manager"], stripped["worker"])

    def test_common_part_has_all_placeholders(self):
        for token in ("{name}", "{role}", "{group}", "{key}"):
            self.assertIn(token, text_of("manager"))
            self.assertIn(token, text_of("worker"))

    def test_role_part_is_the_only_difference(self):
        manager_block = ROLE_BLOCK.search(text_of("manager")).group(0)
        self.assertIn("only you recruit, assign and chase work", manager_block)      # only managers learn how to be a manager
        self.assertNotIn("only you recruit, assign and chase work", text_of("worker"))  # the worker one does not teach this
        self.assertNotIn("recruit.py", text_of("worker"))             # nor mention how to recruit

    def test_both_tell_how_to_see_their_peers(self):
        for role in ROLES:
            # Run scripts directly (the shebang picks the interpreter); `python3 …` breaks on machines below 3.11
            self.assertIn("./.aaio/roster.py", text_of(role))
            self.assertNotIn("python3 .aaio/roster.py", text_of(role))


if __name__ == "__main__":
    unittest.main()
