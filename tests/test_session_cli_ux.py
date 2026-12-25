"""验证 session purge 和 gc 的 --dry-run 只预览，不删除。"""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from sessions import cli as session_cli  # noqa: E402
from sessions import gc as gc_domain  # noqa: E402
from sessions.model import SessionInfo  # noqa: E402


def load_cli():
    loader = importlib.machinery.SourceFileLoader("devflow_ux_cli", str(ROOT / "bin/devflow-cli"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


cli = load_cli()
SID_A = "00000000-0000-4000-8000-00000000000a"
SID_B = "00000000-0000-4000-8000-00000000000b"


class SessionUxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"HOME": temp.name, "ANTIGRAVITY_GEMINI_DIR": temp.name})
        env.start()
        self.addCleanup(env.stop)
        previous_error = session_cli._CLI_ERROR
        self.addCleanup(setattr, session_cli, "_CLI_ERROR", previous_error)
        self.parser = cli.build_parser()
        self.codex = Mock()
        self.codex.discover.return_value = [SessionInfo("codex", SID_A, 2), SessionInfo("codex", SID_B, 1)]
        providers = patch.dict(session_cli.PROVIDERS, {"codex": self.codex, "claude": Mock(), "antigravity": Mock()})
        providers.start()
        self.addCleanup(providers.stop)

    def run_cli(self, *argv):
        args = self.parser.parse_args(["session", *argv])
        output = io.StringIO()
        with patch.object(sys.stdin, "isatty", return_value=False), \
                patch("builtins.input", return_value="") as prompt, \
                contextlib.redirect_stdout(output):
            args.func(args)
        return output.getvalue(), prompt

    def test_purge_dry_run_lists_targets_and_deletes_nothing(self):
        out, prompt = self.run_cli("purge", "--agent", "codex", "--dry-run")
        self.codex.purge.assert_not_called()
        prompt.assert_not_called()
        self.assertIn("[dry-run] codex: would purge 2 session(s)", out)
        self.assertIn(SID_A, out)

    def test_gc_dry_run_only_previews(self):
        with patch.object(gc_domain, "preview", return_value=0) as preview, \
                patch.object(gc_domain, "run") as run:
            self.run_cli("gc", "--agent", "claude", "--dry-run")
        run.assert_not_called()
        self.assertEqual(preview.call_args.args[0], ["claude"])


if __name__ == "__main__":
    unittest.main()
