"""devflow-cli plugin（lib/plugin.py）的离线单测。

用假 runner 模拟 claude / codex / agy 的 plugin 命令（JSON 形状照本机 Claude Code 2.1、
Codex 0.172 与 agy 1.5.22 的实测输出），不调用、不改动任何真实客户端。fixture 的市场名与插件名
故意不用 evolvereix / devflow，确认代码只从 marketplace.json 读身份、没有写死。
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import plugin  # noqa: E402

MARKET = "mkt"
PLUGIN_ID = "demo@mkt"


def completed(cmd, code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(cmd, code, stdout, stderr)


class FakeClients:
    """记录各客户端命令，按真实客户端的语义改状态。"""

    def __init__(self):
        self.calls = []
        self.market = {}     # client -> (kind, source)
        self.installed = {}  # client -> version

    def which(self, name):
        return f"/usr/local/bin/{name}" if name in ("claude", "codex", "agy") else None

    def actions(self):
        """改状态的命令（去掉只读的 list 查询），便于断言。"""
        return [" ".join(c) for c in self.calls if "list" not in c]

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        client, args = cmd[0], cmd[2:]
        if client == "claude":
            return self.claude(cmd, args)
        if client == "codex":
            return self.codex(cmd, args)
        if client == "agy":
            return self.agy(cmd, args)
        raise AssertionError(f"unexpected client: {client}")

    def claude(self, cmd, args):
        if args == ["marketplace", "list", "--json"]:
            rows = []
            if "claude" in self.market:
                kind, source = self.market["claude"]
                field = "path" if kind == "directory" else "url"
                rows.append({"name": MARKET, "source": kind, field: source})
            return completed(cmd, stdout=json.dumps(rows))
        if args == ["list", "--json"]:
            rows = [{"id": "other@builtin", "version": "unknown", "scope": "user", "enabled": True}]
            if "claude" in self.installed:
                rows.insert(0, {"id": PLUGIN_ID, "version": self.installed["claude"], "scope": "user", "enabled": True})
            return completed(cmd, stdout=json.dumps(rows))
        if args[:2] == ["marketplace", "add"]:
            self.market["claude"] = ("directory", args[2])
            return completed(cmd, stdout="Successfully added marketplace: mkt")
        if args == ["install", PLUGIN_ID]:
            self.installed["claude"] = "1.0.0"
            return completed(cmd, stdout="ok")
        if args == ["uninstall", PLUGIN_ID]:
            self.installed.pop("claude")
            return completed(cmd, stdout="ok")
        if args == ["marketplace", "remove", MARKET]:
            self.market.pop("claude")
            return completed(cmd, stdout="ok")
        raise AssertionError(f"unexpected claude command: {cmd}")

    def codex(self, cmd, args):
        if args == ["marketplace", "list", "--json"]:
            rows = []
            if "codex" in self.market:
                kind, source = self.market["codex"]
                rows.append({"name": MARKET, "root": source,
                             "marketplaceSource": {"sourceType": kind, "source": source}})
            return completed(cmd, stdout=json.dumps({"marketplaces": rows}), stderr="WARNING: noise\n")
        if args == ["list", "--marketplace", MARKET, "--json"]:
            rows = []
            if "codex" in self.installed:
                rows.append({"pluginId": PLUGIN_ID, "version": self.installed["codex"],
                             "installed": True, "enabled": True})
            return completed(cmd, stdout=json.dumps({"installed": rows, "available": []}))
        if args[:2] == ["marketplace", "add"]:
            self.market["codex"] = ("local", args[2])
            return completed(cmd, stdout="{}")
        if args == ["add", PLUGIN_ID]:
            self.installed["codex"] = "1.0.0"
            return completed(cmd, stdout="{}")
        if args == ["marketplace", "upgrade", MARKET]:
            # 实测：本地目录市场 upgrade 直接失败。
            if self.market["codex"][0] == "local":
                return completed(cmd, 1, stderr="Error: marketplace mkt is not configured as a Git marketplace")
            return completed(cmd, stdout="{}")
        if args == ["remove", PLUGIN_ID]:
            self.installed.pop("codex", None)
            return completed(cmd, stdout="{}")
        if args == ["marketplace", "remove", MARKET]:
            self.market.pop("codex")
            return completed(cmd, stdout="{}")
        raise AssertionError(f"unexpected codex command: {cmd}")

    def agy(self, cmd, args):
        if args == ["list", "--json"]:
            rows = [{"name": "other", "enabled": True, "version": "2.0.0", "source": "antigravity"}]
            if "agy" in self.installed:
                rows.append({"name": "demo", "enabled": True,
                             "version": self.installed["agy"], "source": "antigravity"})
            return completed(cmd, stdout=json.dumps(rows))
        if len(args) == 2 and args[0] == "install" and Path(args[1]).is_dir():
            self.installed["agy"] = "1.0.0"
            return completed(cmd, stdout="ok")
        if args == ["uninstall", "demo"]:
            self.installed.pop("agy")
            return completed(cmd, stdout="ok")
        raise AssertionError(f"unexpected agy command: {cmd}")


def write_repo(root: Path) -> None:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": MARKET, "plugins": [{"name": "demo", "source": "./plugins/demo"}]}),
        encoding="utf-8",
    )
    for manifest_dir in (".claude-plugin", ".codex-plugin", ".antigravity-plugin"):
        path = root / "plugins" / "demo" / manifest_dir / "plugin.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8")


class PluginFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        write_repo(self.root)
        self.fake = FakeClients()

    def tearDown(self):
        self.temp.cleanup()

    def manager(self):
        return plugin.Plugins(self.root, runner=self.fake, which=self.fake.which)

    def run_cmd(self, method):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            getattr(self.manager(), method)()
        return out.getvalue()


class Redaction(unittest.TestCase):
    def test_signed_query_values_are_filtered_in_both_diagnostics(self):
        for key in ("X-Amz-Signature", "SiG", "signature", "X-Goog-Signature", "X-Amz-Credential",
                    "X-Amz-Security-Token", "AWSAccessKeyId", "s%69g", "key-pair-id", "Policy"):
            with self.subTest(key=key):
                source = f"https://example.com/repo?ref=main&{key}=fixture%2Fvalue==&keep=yes"
                self.assertEqual(plugin._safe_source(source), "https://example.com/repo?ref=main&keep=yes")
                self.assertEqual(plugin.redact(source), source.replace("fixture%2Fvalue==", "[REDACTED]"))


class Install(PluginFixture):
    def test_installs_into_every_detected_client(self):
        out = self.run_cmd("install")
        self.assertEqual(self.fake.actions(), [
            f"claude plugin marketplace add {self.root}",
            f"claude plugin install {PLUGIN_ID}",
            f"codex plugin marketplace add {self.root}",
            f"codex plugin add {PLUGIN_ID}",
            f"agy plugin install {self.root / 'plugins' / 'demo'}",
        ])
        self.assertIn("已安装 demo@mkt（1.0.0）", out)
        self.assertIn("Antigravity：已安装 demo（1.0.0）", out)
        self.assertIn("新开会话后生效", out)

    def test_same_name_market_from_other_source_is_refused(self):
        self.fake.market["claude"] = ("git", "git@example.com:someone/demo.git")
        with self.assertRaises(RuntimeError) as caught:
            self.run_cmd("install")
        message = str(caught.exception)
        self.assertIn("claude plugin marketplace remove mkt", message)
        self.assertIn("git@example.com:someone/demo.git", message)
        # 不自动删、不往别的来源上装；另一个客户端照常装好。
        self.assertNotIn("claude", self.fake.installed)
        self.assertEqual(self.fake.market["claude"][0], "git")
        self.assertIn("codex", self.fake.installed)


class Update(PluginFixture):
    def test_codex_git_market_upgrades_first(self):
        self.fake.market["codex"] = ("git", "git@example.com:x/demo.git")
        self.fake.installed["codex"] = "1.0.0"
        self.run_cmd("update")
        self.assertEqual(self.fake.actions(), [
            f"codex plugin marketplace upgrade {MARKET}",
            f"codex plugin add {PLUGIN_ID}",
        ])


class Uninstall(PluginFixture):
    def test_uninstalls_plugin_then_removes_market(self):
        self.run_cmd("install")
        self.fake.calls.clear()
        out = self.run_cmd("uninstall")
        self.assertEqual(self.fake.actions(), [
            f"claude plugin uninstall {PLUGIN_ID}",
            f"claude plugin marketplace remove {MARKET}",
            f"codex plugin remove {PLUGIN_ID}",
            f"codex plugin marketplace remove {MARKET}",
            "agy plugin uninstall demo",
        ])
        self.assertIn("Antigravity：已卸载 demo", out)
        self.assertEqual(self.fake.installed, {})
        self.assertEqual(self.fake.market, {})


if __name__ == "__main__":
    unittest.main()
