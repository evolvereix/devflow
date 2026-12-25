import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/devflow-cli"


class SkillSync(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.source = self.home / ".agents/skills"
        self.target = self.home / ".claude/skills"
        self.env = {
            **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(self.home),
            "AGENTS_SKILLS_DIR": "",
            "CLAUDE_CONFIG_DIR": "",
        }

    def sync(self):
        return subprocess.run(
            [sys.executable, CLI, "skill", "sync"],
            cwd=self.home, env=self.env, check=True, capture_output=True, text=True,
        ).stdout

    def skill(self, path):
        path.mkdir(parents=True)
        (path / "SKILL.md").touch()

    def test_preserve_conflicts_including_dangling_external_link(self):
        self.target.mkdir(parents=True)
        external = self.home / "external"
        self.skill(external)
        for name in ("directory", "file", "external", "broken"):
            self.skill(self.source / name)
        (self.target / "directory").mkdir()
        (self.target / "file").write_text("mine")
        (self.target / "external").symlink_to(external)
        (self.target / "broken").symlink_to(external / "missing")

        output = self.sync()
        self.assertIn("linked=0 removed=0 unchanged=0 skipped=4", output)
        for name in ("directory", "file", "external", "broken"):
            self.assertIn(f"warning: skipped {self.target / name} "
                          f"(already exists and does not point to {self.source / name})", output)
        self.assertTrue((self.target / "directory").is_dir())
        self.assertEqual((self.target / "file").read_text(), "mine")
        self.assertEqual(os.readlink(self.target / "external"), str(external))
        self.assertEqual(os.readlink(self.target / "broken"), str(external / "missing"))
