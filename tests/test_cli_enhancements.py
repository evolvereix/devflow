"""覆盖三批增强能力与审查修复项的离线单测（CI 无全局 git 配置环境下亦可独立通过）。"""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, create_autospec, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import doctor as doctor_mod  # noqa: E402
import plugin as plugin_mod  # noqa: E402
import selfupdate as selfupdate_mod  # noqa: E402
import skills as skills_mod  # noqa: E402
from sessions import cli as session_cli  # noqa: E402
from sessions import gc as gc_domain  # noqa: E402
from sessions import render  # noqa: E402
from sessions.model import SessionInfo  # noqa: E402
from test_plugin import FakeClients, write_repo  # noqa: E402
from test_selfupdate import GIT_ENV, git, seed_worktree  # noqa: E402

SID_CLAUDE = "11111111-aaaa-4000-8000-000000000001"
SID_CODEX_1 = "22222222-bbbb-4000-8000-000000000002"
SID_CODEX_2 = "22222222-cccc-4000-8000-000000000003"
SID_CODEX_SUB = "22222222-dddd-4000-8000-000000000005"
SID_ANTIGRAVITY = "33333333-dddd-4000-8000-000000000004"


def _load_cli():
    name = "devflow_enhancements_cli"
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "bin/devflow-cli"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


class HelpAndNavigationTests(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()
        self.parser = self.cli.build_parser()

    def _run_main(self, *argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = self.cli.main(list(argv))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 0
        return rc, out.getvalue(), err.getvalue()

    def test_root_help_is_concise_and_lists_top_level_commands(self):
        rc, out, _ = self._run_main("--help")
        self.assertEqual(rc, 0)
        for cmd in ("session", "plugin", "skill", "doctor", "update"):
            self.assertIn(cmd, out)
        self.assertRegex(out, r"-v, --version\s+显示版本号")
        # 根帮助保持一屏精炼，不再倾泻全量“我想…”场景区块
        self.assertNotIn("\n我想…\n", out)
        self.assertLessEqual(len(out.splitlines()), 32)

    def test_domain_help_lists_subcommands_before_examples(self):
        rc, out, _ = self._run_main("session", "--help")
        self.assertEqual(rc, 0)
        for sub in ("list", "show", "resume", "purge", "gc", "set-provider", "refresh"):
            self.assertIn(sub, out)
        self.assertLess(out.index("命令"), out.index("常用示例"))

        rc_help, out_help, _ = self._run_main("help", "session")
        self.assertEqual(rc_help, 0)
        self.assertEqual(out_help, out)

    def test_guide_and_completion(self):
        rc, out, _ = self._run_main("guide", "session")
        self.assertEqual(rc, 0)
        self.assertIn("我想…", out)
        self.assertIn("session list", out)

        for shell in ("zsh", "bash", "fish"):
            rc, script, _ = self._run_main("completion", shell)
            self.assertEqual(rc, 0)
            self.assertIn("session", script)
            self.assertIn("doctor", script)
            self.assertIn("devflow-cli", script)
            # 自动补全应覆盖核心枚举值（--agent / --sort / --group-by / --visibility）
            self.assertIn("antigravity", script)
            self.assertIn("desktop-deleted", script)
            self.assertIn("project", script)

    def test_typo_suggestions_and_global_no_color_flags(self):
        rc, _, err = self._run_main("sesion")
        self.assertEqual(rc, 2)
        self.assertIn("did you mean", err)
        self.assertIn("'session'", err)

        rc_sub, _, err_sub = self._run_main("session", "lst")
        self.assertEqual(rc_sub, 2)
        self.assertIn("'list'", err_sub)

        rc_opt, _, err_opt = self._run_main("session", "list", "--sort", "szie")
        self.assertEqual(rc_opt, 2)
        self.assertIn("valid choices: time, size", err_opt)

        # --no-color 支持放在子命令前后任意位置，且 NO_COLOR 优先于 FORCE_COLOR
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertTrue(render.color_enabled())
            rc_nc, out_nc, _ = self._run_main("session", "--help", "--no-color")
            self.assertEqual(rc_nc, 0)
            self.assertNotIn("\033[", out_nc)
            # 执行完毕后不应污染进程级 NO_COLOR
            self.assertNotIn("NO_COLOR", os.environ)

    def test_broken_pipe_exits_cleanly_without_traceback(self):
        with subprocess.Popen(
            [sys.executable, str(ROOT / "bin/devflow-cli"), "completion", "fish"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            proc.stdout.readline()
            proc.stdout.close()
            err = proc.stderr.read()
            proc.stderr.close()
            rc = proc.wait()
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")

    def test_repo_validate_json(self):
        rc, out, err = self._run_main("repo", "validate", "--all", "--json")
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(payload["total_skills"], 1)
        self.assertIn("devflow", payload["plugins"])


class RenderAndSmartFooterTests(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()
        self.parser = self.cli.build_parser()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"HOME": temp.name, "CODEX_HOME": temp.name, "ANTIGRAVITY_GEMINI_DIR": temp.name})
        env.start()
        self.addCleanup(env.stop)
        now = time.time()
        self.sessions = [
            SessionInfo("claude", SID_CLAUDE, now - 60, title="Claude Task", cwd="/tmp/alpha",
                        visibility="desktop+local", size_bytes=20 * 1024 * 1024),
            SessionInfo("codex", SID_CODEX_1, now - 120, title="Codex Alpha", cwd="/tmp/alpha",
                        visibility="desktop+local", profile="work", model_provider="custom_missing",
                        size_bytes=5 * 1024 * 1024),
            SessionInfo("codex", SID_CODEX_2, now - 40 * 86400, title="Old Codex Job", cwd="/tmp/beta",
                        visibility="local-only", inferred_profile="guessed", model_provider="openai",
                        size_bytes=120 * 1024 * 1024),
            SessionInfo("antigravity", SID_ANTIGRAVITY, now - 300, title="Antigravity Design", cwd="/tmp/alpha",
                        visibility="desktop+local", surface="app", size_bytes=80 * 1024 * 1024),
        ]
        self.codex_sub = SessionInfo(
            "codex", SID_CODEX_SUB, now - 150, title="Sub Codex", cwd="/tmp/alpha",
            visibility="local-only", is_subagent=True, parent_id=SID_CODEX_1, size_bytes=1024,
        )
        self.claude_sub = SessionInfo(
            "claude", "agent-c1", now - 50, title="Sub Claude", cwd="/tmp/alpha",
            visibility="local-only", is_subagent=True, parent_id=SID_CLAUDE, size_bytes=512,
        )

        def _claude_discover(preview_chars=120, include_archived=False, include_subagents=False, **_kw):
            return [self.sessions[0], self.claude_sub] if include_subagents else [self.sessions[0]]

        def _codex_discover(preview_chars=120, include_archived=False, include_subagents=False, strict_state=False, **_kw):
            base = [self.sessions[1], self.sessions[2]]
            return [*base, self.codex_sub] if include_subagents else base

        def _antigravity_discover(preview_chars=120, include_archived=False, include_subagents=False, **_kw):
            return [self.sessions[3]]

        self.mock_providers = {
            "claude": Mock(discover=create_autospec(_claude_discover, side_effect=_claude_discover),
                           owns_session=Mock(side_effect=lambda sid: sid == SID_CLAUDE),
                           purge=Mock(return_value=0)),
            "codex": Mock(DEFAULT_PROVIDER="openai",
                          discover=create_autospec(_codex_discover, side_effect=_codex_discover),
                          owns_session=Mock(side_effect=lambda sid: sid in (SID_CODEX_1, SID_CODEX_2, SID_CODEX_SUB)),
                          resolve_list_profiles=Mock(),
                          known_providers=Mock(return_value={"openai": ["builtin"]}),
                          suggest_provider=Mock(return_value="openai"),
                          purge=Mock(return_value=0)),
            "antigravity": Mock(discover=create_autospec(_antigravity_discover, side_effect=_antigravity_discover),
                                owns_session=Mock(side_effect=lambda sid: sid == SID_ANTIGRAVITY),
                                purge=Mock(return_value=0)),
        }
        p1 = patch.dict(session_cli.PROVIDERS, self.mock_providers)
        p2 = patch.object(session_cli, "codex_provider", self.mock_providers["codex"])
        p3 = patch.object(gc_domain, "orphan_summary", return_value=(0, 0))
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

    def _run_session(self, *argv, isatty=False, answer=""):
        args = self.parser.parse_args(["session", *argv])
        out = io.StringIO()
        with patch.object(sys.stdin, "isatty", return_value=isatty), \
                patch("builtins.input", return_value=answer) as prompt, \
                contextlib.redirect_stdout(out):
            args.func(args)
        return out.getvalue(), prompt

    def test_brand_colors_badges_and_no_empty_profile_clutter(self):
        with patch.dict(os.environ, {"COLORTERM": "truecolor"}):
            colored = render.render_text(
                self.sessions, color=True, width=100, undefined_providers={"custom_missing"}
            )
            # Desktop 端用各家桌面产品名并加粗：[claude] / [chatgpt] / [antigravity]
            self.assertIn(f"\033[1;{render.AGENT_THEME_TRUECOLOR['claude']}m[claude]\033[0m", colored)
            self.assertIn(f"\033[1;{render.AGENT_THEME_TRUECOLOR['codex']}m[chatgpt]\033[0m", colored)
            # 仅 CLI 端用 CLI 产品名并去粗体：[codex]
            self.assertIn(f"\033[{render.AGENT_THEME_TRUECOLOR['codex']}m[codex]\033[0m", colored)
            self.assertIn(f"\033[1;{render.AGENT_THEME_TRUECOLOR['antigravity']}m[antigravity]\033[0m", colored)
            self.assertIn("custom_missing [未定义]", colored)

        plain = render.render_text(self.sessions, color=False, width=100)
        self.assertNotIn("profile: -", plain)
        self.assertNotIn("provider: -", plain)
        self.assertNotIn("[agy]", plain)
        # 常规 Desktop / CLI 已吸收进首行产品徽标，次行不再重复写 Desktop / CLI
        self.assertNotIn("Desktop · " + SID_ANTIGRAVITY, plain)
        self.assertNotIn("CLI · " + SID_CODEX_2, plain)
        self.assertIn(SID_ANTIGRAVITY, plain)
        self.assertIn(SID_CODEX_2, plain)
        # Codex 独有的 profile / provider 单独一行，不挤在 UUID 行里被截断
        self.assertIn("profile: work · provider: custom_missing", plain)

        # 右侧特殊状态与体积右对齐（同一目标宽度）
        special = [
            SessionInfo("claude", SID_CLAUDE, time.time() - 60, title="Deleted Chat", cwd="/tmp/alpha",
                        visibility="desktop-deleted", size_bytes=3 * 1024 * 1024,
                        prior_session_ids=["p1", "p2"]),
        ]
        aligned = render.render_text(special, color=False, width=100)
        line1 = next(l for l in aligned.splitlines() if "Deleted Chat" in l)
        line2 = next(l for l in aligned.splitlines() if SID_CLAUDE in l)
        self.assertIn("2 snapshots · desktop-deleted", line2)
        self.assertEqual(render._cell_width(line1), render._cell_width(line2))

        # 合并临时工作区、系统路径精简、以及分组标题严格对齐到分隔线宽度
        home = Path.home()
        scratch_sessions = [
            SessionInfo("claude", SID_CLAUDE, time.time() - 60, title="账单汇总",
                        cwd=str(home / "Library/Application Support/Claude/scratch-workspaces/34410888-7e83-4652-9be6-ed2eb8985c51/scratch-2026-12-14-3a6811"),
                        visibility="desktop+local", size_bytes=39 * 1024 * 1024),
            SessionInfo("claude", "11111111-aaaa-4000-8000-000000000099", time.time() - 120, title="Ongoing",
                        cwd=str(home / "Library/Application Support/Claude/scratch-workspaces/34410888-7e83-4652-9be6-ed2eb8985c51/scratch-2026-12-16-95541e"),
                        visibility="desktop+local", size_bytes=1 * 1024 * 1024),
            SessionInfo("codex", SID_CODEX_1, time.time() - 180, title="Codex Temp",
                        cwd=str(home / "Developer/Codex/2026-12-31/new-chat"),
                        visibility="desktop+local", size_bytes=1 * 1024 * 1024),
            SessionInfo("claude", SID_CODEX_2, time.time() - 240, title="Surge Docs",
                        cwd=str(home / "Library/Mobile Documents/iCloud~com~nssurge~inc/Documents"),
                        visibility="local-only", size_bytes=2 * 1024 * 1024),
        ]
        grouped_out = render.render_text(scratch_sessions, color=False, width=100)
        self.assertIn("Claude Scratch", grouped_out)
        self.assertIn("Codex Scratch", grouped_out)
        self.assertIn("iCloud/nssurge", grouped_out)
        self.assertNotIn("scratch-2026-12-14-3a6811", grouped_out)
        rule_line = next(l for l in grouped_out.splitlines() if l.startswith("───"))
        claude_hdr = next(l for l in grouped_out.splitlines() if l.startswith("Claude Scratch"))
        self.assertEqual(render._cell_width(claude_hdr), render._cell_width(rule_line))

        # --visibility 别名 cli / desktop 与 local-only / desktop+local 均可用
        out_cli, _ = self._run_session("list", "--visibility", "cli")
        self.assertIn("Old Codex Job", out_cli)
        self.assertNotIn("Claude Task", out_cli)

    def test_unfiltered_and_broad_browse_never_recommend_bulk_purge(self):
        for argv in (
            ("list",),
            ("list", "--since", "7d"),
            ("list", "--agent", "codex"),
            ("list", "--agent", "codex", "--since", "7d"),
            ("list", "--limit", "5"),
        ):
            with self.subTest(argv=argv):
                out, _ = self._run_session(*argv)
                # 绝不推荐按 Agent 全量批量删除；但提供安全的按 ID 预览删除命令
                self.assertNotIn("session purge --agent", out)
                self.assertIn("session purge --dry-run ", out)

        out, _ = self._run_session("list")
        # 应主动识别未定义 provider、超过 30 天的旧会话、项目/客户端/CLI 筛选与按 ID 预览删除；
        # 不再推送低价值的 --since 7d / --sort size 或多条列表中随机猜测的单条 show/resume
        self.assertIn("set-provider --from-provider custom_missing --provider openai", out)
        self.assertIn("session list --older-than 30d", out)
        self.assertIn("session list --project beta", out)
        self.assertIn("session list --group-by agent", out)
        self.assertIn("session list --visibility cli", out)
        self.assertIn("session purge --dry-run <ID>", out)
        self.assertNotIn("--since 7d", out)
        self.assertNotIn("--sort size", out)
        self.assertNotIn("session show", out)
        self.assertNotIn("session resume", out)

    def test_narrowed_filter_recommends_dry_run_purge(self):
        out, _ = self._run_session("list", "--older-than", "30d")
        self.assertIn("Old Codex Job", out)
        self.assertNotIn("Claude Task", out)
        self.assertIn("快捷命令", out)
        # 精确命中单条会话：先给查看/恢复，再给预览清理与过期缓存回收
        self.assertIn("查看会话详情", out)
        self.assertIn("session show 22222222-cccc", out)  # 8 位冲突时自动扩到第二段 13 位
        self.assertIn("session resume 22222222-cccc", out)
        self.assertIn("session purge --agent codex --older-than 30d --dry-run", out)
        self.assertIn("session gc --older-than 30d --dry-run", out)
        self.assertLess(out.index("session show"), out.index("session purge"))

    def test_smart_footer_grouping_empty_sort_and_agent_scope(self):
        # 1. 多 Agent 窄筛选列出所有匹配 Agent 的 --dry-run 清理命令，同时带细化筛选（不乱猜单条 show/resume）
        out_multi, _ = self._run_session("list", "--project", "alpha")
        self.assertIn("快捷命令", out_multi)
        self.assertIn("session purge --agent claude --project alpha --dry-run", out_multi)
        self.assertIn("session purge --agent codex --project alpha --dry-run", out_multi)
        self.assertIn("session purge --agent antigravity --project alpha --dry-run", out_multi)
        self.assertIn("session list --project alpha --verbose", out_multi)
        self.assertNotIn("session show", out_multi)
        self.assertNotIn("session resume", out_multi)

        # 2. 按体积排序态：延续 --sort size 给大户项目/客户端/CLI 筛选
        out_size, _ = self._run_session("list", "--sort", "size")
        self.assertIn("session list --project beta --sort size", out_size)
        self.assertIn("session list --group-by agent --sort size", out_size)
        self.assertNotIn("按体积排序", out_size)

        # 3. 单 Agent 浏览态：保留 --agent 作用域，绝不推荐 --group-by agent；
        #    Codex 有已定义自定义 profile 时，给出从该 profile 迁移到目标服务商的 set-provider 命令
        self.mock_providers["codex"].known_providers.return_value = {
            "openai": ["builtin"],
            "game": ["config"],
        }
        self.sessions[2].profile = "game"
        self.sessions[2].model_provider = "game"
        out_codex, _ = self._run_session("list", "--agent", "codex")
        self.assertIn("session list --agent codex --older-than 30d", out_codex)
        self.assertIn("session list --agent codex --project beta", out_codex)
        self.assertIn("session list --agent codex --visibility cli", out_codex)
        self.assertIn("session set-provider --profile game --provider openai", out_codex)
        self.assertIn("session purge --dry-run <ID>", out_codex)
        self.assertNotIn("--group-by agent", out_codex)

        # 单 Agent 仅命中 1 条会话时，给出该会话的查看/恢复与按 ID 预览删除
        out_claude, _ = self._run_session("list", "--agent", "claude")
        self.assertNotIn("--group-by agent", out_claude)
        self.assertIn("session show 11111111", out_claude)
        self.assertIn("session resume 11111111", out_claude)
        self.assertIn("session purge --dry-run 11111111", out_claude)

        # 4. 空结果态按当前条件逐步放宽筛选
        out_empty, _ = self._run_session("list", "-q", "no_such_session_xyz")
        self.assertIn("no sessions found", out_empty)
        self.assertIn("查看全部会话", out_empty)
        self.assertIn("devflow-cli session list", out_empty)

        out_empty_agent, _ = self._run_session("list", "--agent", "codex", "-q", "no_such_session_xyz", "--since", "7d")
        self.assertIn("跨客户端重搜", out_empty_agent)
        self.assertIn("devflow-cli session list --since 7d --query no_such_session_xyz", out_empty_agent)
        self.assertIn("去掉时间范围", out_empty_agent)
        self.assertIn("devflow-cli session list --agent codex --query no_such_session_xyz", out_empty_agent)

        # 5. PATH 绝对路径调用时压缩为简洁的 devflow-cli，相对路径保留原样
        fake_bin = Path(os.environ["HOME"]) / "devflow-cli"
        fake_bin.write_text("", encoding="utf-8")
        with patch.object(sys, "argv", [str(fake_bin)]), \
                patch.object(session_cli.shutil, "which", return_value=str(fake_bin)):
            self.assertEqual(session_cli._cli_executable(), "devflow-cli")
        with patch.object(sys, "argv", ["./bin/devflow-cli"]):
            self.assertEqual(session_cli._cli_executable(), "./bin/devflow-cli")

    def test_query_group_by_and_sort_by_size(self):
        out_q, _ = self._run_session("list", "-q", "antigravity")
        self.assertIn("Antigravity Design", out_q)
        self.assertNotIn("Claude Task", out_q)

        out_size, _ = self._run_session("list", "--group-by", "agent", "--sort", "size")
        self.assertLess(out_size.index("Old Codex Job"), out_size.index("Codex Alpha"))

    def test_short_prefix_show_resume_guessed_profile_and_subagent_parity(self):
        out_show, _ = self._run_session("show", "33333333")
        self.assertIn(SID_ANTIGRAVITY, out_show)
        self.assertIn("agy --resume " + SID_ANTIGRAVITY, out_show)

        # 显式记录的 profile 直接传 --profile
        out_json, _ = self._run_session("show", "22222222-bbbb", "--json")
        data = json.loads(out_json)
        self.assertEqual(data["session_id"], SID_CODEX_1)
        self.assertFalse(data["provider_defined"])
        self.assertEqual(data["resume_command"], f"codex --profile work resume {SID_CODEX_1}")

        # 仅按服务商推断出的 profile 不直接塞进 --profile，改为打印提示
        out_inferred, _ = self._run_session("resume", "22222222-cccc", "--dry-run")
        self.assertIn(f"[dry-run] codex resume {SID_CODEX_2}", out_inferred)
        self.assertNotIn("[dry-run] codex --profile guessed", out_inferred)
        self.assertIn("推断可能是 guessed", out_inferred)

        # Codex subagent：show 与 resume 行为一致（均支持恢复）
        out_sub_show, _ = self._run_session("show", "22222222-dddd", "--json")
        self.assertEqual(json.loads(out_sub_show)["resume_command"], f"codex resume {SID_CODEX_SUB}")
        out_sub_res, _ = self._run_session("resume", "22222222-dddd", "--dry-run")
        self.assertIn(f"codex resume {SID_CODEX_SUB}", out_sub_res)

        # Claude subagent：show 与 resume 行为一致（均不可单独恢复）
        out_csub_show, _ = self._run_session("show", "agent-c1", "--json")
        self.assertIsNone(json.loads(out_csub_show)["resume_command"])
        with self.assertRaisesRegex(self.cli.CliError, "Claude subagent"):
            self._run_session("resume", "agent-c1", "--dry-run")

        # 模糊短前缀必须报错提示消歧
        with self.assertRaisesRegex(self.cli.CliError, "ambiguous session prefix"):
            self._run_session("show", "22222222")

        # session show 遇到未定义 Codex provider 时给出 set-provider 修复命令；子会话展示友好可见端标签
        self.sessions[1].subagent_ids = [SID_CODEX_SUB]
        out_undef_text, _ = self._run_session("show", "22222222-bbbb")
        self.assertIn("修复未定义服务商", out_undef_text)
        self.assertIn(f"session set-provider {SID_CODEX_1} --provider openai", out_undef_text)
        self.assertNotIn("local-only", out_undef_text)
        self.assertIn("CLI", out_undef_text)

        # session resume --dry-run --json 与护栏
        out_res_json, _ = self._run_session("resume", "33333333", "--dry-run", "--json")
        res_data = json.loads(out_res_json)
        self.assertTrue(res_data["dry_run"])
        self.assertEqual(res_data["agent"], "antigravity")
        self.assertEqual(res_data["argv"], ["agy", "--resume", SID_ANTIGRAVITY])
        with self.assertRaisesRegex(self.cli.CliError, "--json on `session resume` requires --dry-run"):
            self._run_session("resume", "33333333", "--json")

    def test_strict_numeric_and_duration_validation(self):
        with self.assertRaisesRegex(self.cli.CliError, "--limit must be a positive integer"):
            self._run_session("list", "--limit", "0")
        with self.assertRaisesRegex(self.cli.CliError, "--limit must be a positive integer"):
            self._run_session("list", "--limit", "-3")
        with self.assertRaisesRegex(self.cli.CliError, "positive duration"):
            self._run_session("list", "--older-than", "0d")
        with self.assertRaisesRegex(self.cli.CliError, "positive duration"):
            self._run_session("list", "--since", "0m")
        with self.assertRaisesRegex(self.cli.CliError, "--preview-chars must be a non-negative integer"):
            self._run_session("list", "--preview-chars", "-1")

    def test_prefix_safety_fail_closed_min_length_and_purge_confirmation(self):
        # 1. purge / set-provider 拒绝少于 8 位的短前缀
        with self.assertRaisesRegex(self.cli.CliError, "at least 8 characters"):
            self._run_session("purge", "1111", "--dry-run")
        with self.assertRaisesRegex(self.cli.CliError, "at least 8 characters"):
            self._run_session("set-provider", "2222")

        # 2. 任一存储不可读时 fail-closed，绝不靠漏扫出的「唯一命中」误删
        self.mock_providers["antigravity"].discover.side_effect = sqlite3.OperationalError("database is locked")
        with self.assertRaisesRegex(self.cli.CliError, "antigravity store is unreadable"):
            self._run_session("purge", "11111111", "--dry-run")
        # 恢复正常
        self.mock_providers["antigravity"].discover.side_effect = lambda **_kw: [self.sessions[3]]

        # 3. 短前缀 purge 必须打印完整匹配 ID 并要求确认（非交互无 --yes 拒绝；TTY 可取消；--yes 执行）
        with self.assertRaisesRegex(self.cli.CliError, "without confirmation"):
            self._run_session("purge", "11111111", isatty=False)
        self.mock_providers["claude"].purge.assert_not_called()

        out_abort, prompt = self._run_session("purge", "11111111", isatty=True, answer="n")
        self.assertIn(f"resolved prefix '11111111' -> claude:{SID_CLAUDE}", out_abort)
        self.assertIn("aborted", out_abort)
        prompt.assert_called_once()
        self.mock_providers["claude"].purge.assert_not_called()

        out_yes, _ = self._run_session("purge", "11111111", "--yes", isatty=False)
        self.assertIn(f"resolved prefix '11111111' -> claude:{SID_CLAUDE}", out_yes)
        self.mock_providers["claude"].purge.assert_called_once()

    def test_purge_and_gc_dry_run_json_and_guard(self):
        out_purge, _ = self._run_session("purge", "11111111", "--dry-run", "--json")
        data = json.loads(out_purge)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["targets"][0]["session_id"], SID_CLAUDE)

        with self.assertRaisesRegex(self.cli.CliError, "--json on `session purge` requires --dry-run"):
            self._run_session("purge", "11111111", "--json")

        with patch.object(gc_domain, "preview_data", return_value={"dry_run": True, "total_count": 1, "total_size_bytes": 10}):
            out_gc, _ = self._run_session("gc", "--dry-run", "--json")
        self.assertEqual(json.loads(out_gc)["total_count"], 1)

        with self.assertRaisesRegex(self.cli.CliError, "--json on `session gc` requires --dry-run"):
            self._run_session("gc", "--json")


class SkillListAndDoctorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.repo = self.home / "repo"
        write_repo(self.repo)
        self.env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "DEVFLOW_HOME": str(self.home / ".devflow"),
            "AGENTS_SKILLS_DIR": str(self.home / ".agents" / "skills"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "CODEX_HOME": str(self.home / ".codex"),
            "ANTIGRAVITY_GEMINI_DIR": str(self.home / ".gemini"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

        for name in ("synced-one", "pending-one"):
            d = self.home / ".agents" / "skills" / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\n", encoding="utf-8")
        claude_skills = self.home / ".claude" / "skills"
        claude_skills.mkdir(parents=True)
        (claude_skills / "synced-one").symlink_to(self.home / ".agents" / "skills" / "synced-one")
        (claude_skills / "misc-dir").mkdir()

        antigravity_only = self.home / ".gemini" / "config" / "skills" / "apple-design"
        antigravity_only.mkdir(parents=True)
        (antigravity_only / "SKILL.md").write_text("---\nname: apple-design\ndescription: test\n---\n", encoding="utf-8")

        (self.home / ".claude" / "CLAUDE.md").write_text("use devflow:browser-routing\n", encoding="utf-8")
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex" / "AGENTS.md").write_text("plain rules\n", encoding="utf-8")
        # Antigravity 支持 ~/.gemini/GEMINI.md 备选规则路径
        (self.home / ".gemini" / "GEMINI.md").write_text("antigravity global rule\n", encoding="utf-8")

    def test_skill_list_and_sync_json(self):
        data = skills_mod.inspect_personal_skills()
        self.assertEqual(data["summary"]["total"], 3)
        self.assertEqual(data["summary"]["pending_sync"], ["pending-one"])
        self.assertEqual(len(data["non_skills"]), 1)

        out = io.StringIO()
        ns = type("Args", (), {"dry_run": True, "json": True})()
        with contextlib.redirect_stdout(out):
            skills_mod.run_skill_sync(ns)
        sync_data = json.loads(out.getvalue())
        self.assertTrue(sync_data["dry_run"])
        self.assertEqual(sync_data["linked"], ["pending-one"])
        self.assertEqual(sync_data["unchanged"], ["synced-one"])

    def test_plugin_status_json_and_doctor_report(self):
        fake = FakeClients()
        fake.installed["claude"] = "0.9.0"
        fake.market["claude"] = ("directory", str(self.repo))
        manager = plugin_mod.Plugins(self.repo, runner=fake, which=fake.which)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            manager.status(as_json=True)
        st = json.loads(out.getvalue())
        self.assertEqual(st["plugin_id"], "demo@mkt")
        claude_entry = next(c for c in st["clients"] if c["agent"] == "claude")
        self.assertFalse(claude_entry["up_to_date"])

        empty_provider = Mock(discover=Mock(return_value=[]))
        with patch.dict(session_cli.PROVIDERS, {"codex": empty_provider, "claude": empty_provider, "antigravity": empty_provider}), \
                patch.object(gc_domain, "orphan_summary", return_value=(3, 4096)):
            report = doctor_mod.collect_report(self.repo, plugin_runner=fake, plugin_which=fake.which)
        self.assertFalse(report["healthy"])
        self.assertTrue(report["instructions"]["drift"])
        self.assertIn("environment", report)
        self.assertIn("version", report["environment"])
        # Antigravity GEMINI.md 被正确识别
        antigravity_inst = next(f for f in report["instructions"]["files"] if f["agent"] == "antigravity")
        self.assertTrue(antigravity_inst["exists"])
        self.assertIn("GEMINI.md", antigravity_inst["path"])
        rendered = doctor_mod.render_report(report, color=False)
        self.assertIn("快捷命令", rendered)
        self.assertIn("devflow-cli plugin update", rendered)
        self.assertIn("devflow-cli skill sync --dry-run", rendered)
        self.assertIn("devflow-cli session gc --dry-run", rendered)

        # doctor --strict 在存在告警时返回退出码 1
        cli = _load_cli()
        parser = cli.build_parser()
        args = parser.parse_args(["doctor", "--strict", "--json"])
        out_strict = io.StringIO()
        with patch.object(doctor_mod, "collect_report", return_value=report), \
                contextlib.redirect_stdout(out_strict):
            with self.assertRaises(SystemExit) as cm:
                args.func(args)
        self.assertEqual(cm.exception.code, 1)
        self.assertFalse(json.loads(out_strict.getvalue())["healthy"])

    def test_doctor_treats_dev_clone_pointing_to_installed_source_as_info(self):
        installed_source = self.home / ".devflow" / "source"
        write_repo(installed_source)
        # 先同步待同步 skill，让环境其余部分完全健康
        (self.home / ".claude" / "skills" / "pending-one").symlink_to(self.home / ".agents" / "skills" / "pending-one")
        fake = FakeClients()
        for agent in ("claude", "codex"):
            fake.installed[agent] = "1.0.0"
            fake.market[agent] = ("directory", str(installed_source))
        fake.installed["agy"] = "1.0.0"

        empty_provider = Mock(discover=Mock(return_value=[]))
        with patch.dict(session_cli.PROVIDERS, {"codex": empty_provider, "claude": empty_provider, "antigravity": empty_provider}), \
                patch.object(gc_domain, "orphan_summary", return_value=(0, 0)):
            report = doctor_mod.collect_report(
                self.repo, plugin_runner=fake, plugin_which=fake.which, install_home=self.home / ".devflow"
            )
        self.assertTrue(report["healthy"])
        claude_entry = next(c for c in report["plugins"]["clients"] if c["agent"] == "claude")
        self.assertTrue(claude_entry["dev_clone_diff"])
        self.assertFalse(claude_entry["source_conflict"])
        rendered = doctor_mod.render_report(report, color=False)
        self.assertIn("当前运行在开发仓库", rendered)
        self.assertNotIn("来源与当前仓库不一致", rendered)


class UpdateCheckJsonTests(unittest.TestCase):
    """独立自包含的 git fixture，不继承 UpdateRefusals，确保 CI 无全局 git 配置时可通过。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.origin = base / "origin.git"
        self.upstream = base / "upstream"
        self.home = base / ".devflow"
        self.clone = self.home / "source"

        clean_env = {k: v for k, v in os.environ.items() if k not in selfupdate_mod.plugins_mod._GIT_LOCATION_VARS}
        clean_env.update(GIT_ENV)
        env_patch = patch.dict(os.environ, clean_env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

        git(base, "init", "--bare", str(self.origin))
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/master")

        self.upstream.mkdir()
        git(self.upstream, "init")
        git(self.upstream, "symbolic-ref", "HEAD", "refs/heads/master")
        seed_worktree(self.upstream)
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-m", "seed")
        git(self.upstream, "remote", "add", "origin", str(self.origin))
        git(self.upstream, "push", "-u", "origin", "master")

        self.home.mkdir(parents=True, exist_ok=True)
        git(base, "clone", str(self.origin), str(self.clone))

    def test_update_check_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            selfupdate_mod.perform_update(self.clone, check=True, as_json=True, home=self.home)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["up_to_date"])
        self.assertEqual(payload["behind_commits"], 0)
        self.assertEqual(payload["local_version"], "1.0.0")


if __name__ == "__main__":
    unittest.main()
