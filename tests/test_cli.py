#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path


def load_cli():
    path = Path(__file__).resolve().parents[1] / "bin" / "devflow-cli"
    loader = importlib.machinery.SourceFileLoader("devflow_cli", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


cli = load_cli()


class SkillPackSelfContained(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.plugins = self.root / "plugins"
        self.old = (cli.ROOT, cli.PLUGINS_DIR)
        cli.ROOT, cli.PLUGINS_DIR = self.root, self.plugins
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        patch = unittest.mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        (self.root / "LICENSE").write_text("Apache License", encoding="utf-8")
        self.write_skill("helper", "# Helper\n\nSee [ref](references/a.md).\n")
        (self.plugins / "devflow" / "skills" / "helper" / "references" / "a.md").write_text(
            "# A\n", encoding="utf-8"
        )

    def tearDown(self):
        cli.ROOT, cli.PLUGINS_DIR = self.old
        self.temp.cleanup()

    def write_skill(self, name: str, body: str) -> None:
        skill = self.plugins / "devflow" / "skills" / name
        (skill / "references").mkdir(parents=True, exist_ok=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} skill\n---\n\n{body}", encoding="utf-8"
        )

    def pack(self, skill_ids):
        args = argparse.Namespace(skill_ids=skill_ids, all=False, dry_run=False)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.command_skill_pack(args)

    def test_pack_excludes_untracked_and_hidden_files_and_includes_root_license(self):
        skill = self.plugins / "devflow" / "skills" / "helper"
        self.track_everything()
        (skill / "generated.txt").write_text("generated", encoding="utf-8")
        (skill / ".secret").write_text("secret", encoding="utf-8")
        self.pack("helper")
        archive = self.root / "dist" / "skills" / "helper-0.0.0.zip"
        with zipfile.ZipFile(archive) as bundle:
            names = set(bundle.namelist())
        self.assertIn("helper/SKILL.md", names)
        self.assertNotIn("helper/generated.txt", names)
        self.assertNotIn("helper/.secret", names)
        self.assertIn("LICENSE", names)

    def track_everything(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
