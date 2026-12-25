"""`devflow-cli doctor` —— 跨 Claude Code / Codex / Antigravity 的一站式只读健康体检。

只读检查四块内容（绝不读取任何密钥或高风险凭证文件）：
1. 客户端与 devflow 插件状态（检测 / 版本 / 市场与来源冲突；识别开发 clone 场景）
2. 个人 Skill 跨端同步状态（~/.agents/skills ↔ ~/.claude/skills、~/.gemini/config/skills）
3. 全局规则文件覆盖度与关键引导一致性（CLAUDE.md / AGENTS.md / GEMINI.md）
4. 本机会话体积与健康度（无主残留、desktop-deleted、未定义 Codex provider、陈旧会话）
"""
from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import List, Optional

from _version import VERSION as CLI_VERSION
import plugin as plugin_mod
import selfupdate as selfupdate_mod
import skills as skills_mod
from sessions import cli as session_cli
from sessions import codex as codex_provider
from sessions import gc as gc_domain
from sessions.render import (
    ALERT_COLOR,
    CMD_COLOR,
    SessionHint,
    WARN_COLOR,
    agent_badge,
    agent_color,
    color_enabled,
    format_size,
    render_quick_commands,
    styler,
    terminal_width,
)

_STALE_DAYS = 30
_CLI_ERROR = RuntimeError
_REAL_ORPHAN_SUMMARY = gc_domain.orphan_summary


def _environment_info(root: Path, install_home: Optional[Path] = None) -> dict:
    home_dir = selfupdate_mod.install_home(install_home)
    installed_source = home_dir / "source"
    bundled = bool(getattr(__loader__, "archive", None))
    if bundled:
        mode = "bundled"
    elif installed_source.exists():
        try:
            mode = "installed" if installed_source.resolve() == root.resolve() else "dev-checkout"
        except OSError:
            mode = "dev-checkout"
    elif plugin_mod.has_marketplace(root):
        mode = "dev-checkout"
    else:
        mode = "standalone"
    sys_name = platform.system()
    os_label = "macOS" if sys_name == "Darwin" else (sys_name or sys.platform)
    return {
        "version": CLI_VERSION,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "platform": os_label,
        "install_mode": mode,
        "root": str(root),
    }


def _short_home(path: Path) -> str:
    home = Path.home()
    try:
        if path.is_relative_to(home):
            return str(Path("~") / path.relative_to(home))
    except ValueError:
        pass
    return str(path)


def _global_instruction_candidates() -> List[tuple[str, List[Path]]]:
    home = Path.home()
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home / ".claude"))
    codex_dir = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
    gemini_dir = Path(os.environ.get("ANTIGRAVITY_GEMINI_DIR") or (home / ".gemini"))
    return [
        ("claude", [claude_dir / "CLAUDE.md"]),
        ("codex", [codex_dir / "AGENTS.md"]),
        ("antigravity", [
            gemini_dir / "config" / "AGENTS.md",
            gemini_dir / "config" / "GEMINI.md",
            gemini_dir / "AGENTS.md",
            gemini_dir / "GEMINI.md",
        ]),
    ]


def _check_instructions() -> dict:
    files = []
    for agent, candidates in _global_instruction_candidates():
        existing = [p for p in candidates if p.is_file()]
        has_non_empty = False
        has_browser_routing = False
        for path in existing:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
                if text.strip():
                    has_non_empty = True
                if "browser-routing" in text:
                    has_browser_routing = True
            except OSError:
                pass
        files.append({
            "agent": agent,
            "path": str(existing[0] if existing else candidates[0]),
            "paths": [str(p) for p in existing],
            "exists": bool(existing),
            "non_empty": has_non_empty,
            "has_browser_routing": has_browser_routing,
        })
    configured = [f["agent"] for f in files if f["has_browser_routing"]]
    missing = [f["agent"] for f in files if f["exists"] and not f["has_browser_routing"]]
    drift = bool(configured) and bool(missing)
    return {
        "files": files,
        "browser_routing_configured": configured,
        "browser_routing_missing": missing,
        "drift": drift,
    }


def _check_plugins(root: Path, runner=None, which=None, install_home: Optional[Path] = None) -> dict:
    which_fn = which or shutil.which
    home_dir = selfupdate_mod.install_home(install_home)
    installed_source = home_dir / "source"
    is_dev_clone = False
    if installed_source.exists():
        try:
            is_dev_clone = installed_source.resolve() != root.resolve()
        except OSError:
            is_dev_clone = False

    if plugin_mod.has_marketplace(root):
        manager = plugin_mod.Plugins(root, runner=runner, which=which_fn)
        data, failures = manager.status_data()
        data["has_repo"] = True
        data["is_dev_clone"] = is_dev_clone
        data["installed_source"] = str(installed_source) if installed_source.exists() else None
        data["errors"] = failures
        for entry in data["clients"]:
            entry["dev_clone_diff"] = False
            if (
                is_dev_clone
                and entry.get("source_conflict")
                and entry.get("market_source")
                and plugin_mod._same_dir(entry["market_source"], installed_source)
            ):
                # 当前运行在开发 clone，而客户端市场正常指向 install.sh 装的 ~/.devflow/source：
                # 属于预期开发态，不计为不健康告警。
                entry["dev_clone_diff"] = True
                entry["source_conflict"] = False
        return data

    clients = []
    for client in plugin_mod.CLIENTS:
        path = which_fn(client.binary)
        clients.append({
            "agent": client.key,
            "label": client.label,
            "binary": client.binary,
            "detected": path is not None,
            "path": path,
            "installed": None,
            "installed_version": None,
            "repo_version": None,
            "up_to_date": None,
            "source_conflict": False,
            "dev_clone_diff": False,
            "error": None,
        })
    return {
        "has_repo": False,
        "is_dev_clone": False,
        "installed_source": None,
        "clients": clients,
        "errors": [],
    }


def _check_sessions() -> dict:
    by_agent = {}
    all_sessions = []
    errors = []
    for name in session_cli.AGENT_ORDER:
        try:
            found = session_cli.PROVIDERS[name].discover(preview_chars=0, include_subagents=False)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
            by_agent[name] = {"count": 0, "size_bytes": 0, "subagents": 0, "error": str(exc)}
            continue
        all_sessions.extend(found)
        by_agent[name] = {
            "count": len(found),
            "size_bytes": sum(s.size_bytes or 0 for s in found),
            "subagents": sum(s.subagent_count for s in found),
            "error": None,
        }

    if gc_domain.orphan_summary is _REAL_ORPHAN_SUMMARY:
        raw_by_agent = gc_domain.orphan_summary_by_agent(list(gc_domain.AGENT_ORDER))
        orphans_count = sum(v["count"] for v in raw_by_agent.values())
        orphans_bytes = sum(v["size_bytes"] for v in raw_by_agent.values())
        orphans_by_agent = {k: v for k, v in raw_by_agent.items() if v["count"]}
    else:
        orphans_count, orphans_bytes = gc_domain.orphan_summary(list(gc_domain.AGENT_ORDER))
        orphans_by_agent = {}
    desktop_deleted = [s for s in all_sessions if s.agent == "claude" and s.visibility == "desktop-deleted"]
    undefined_providers = sorted(session_cli._undefined_codex_providers(all_sessions))
    stale_cutoff = time.time() - _STALE_DAYS * 86400
    stale = [s for s in all_sessions if s.updated_at is not None and s.updated_at < stale_cutoff]

    return {
        "total_count": len(all_sessions),
        "total_size_bytes": sum(s.size_bytes or 0 for s in all_sessions),
        "by_agent": by_agent,
        "orphans": {"count": orphans_count, "size_bytes": orphans_bytes, "by_agent": orphans_by_agent},
        "desktop_deleted": {
            "count": len(desktop_deleted),
            "size_bytes": sum(s.size_bytes or 0 for s in desktop_deleted),
        },
        "undefined_codex_providers": undefined_providers,
        "stale_sessions": {
            "days": _STALE_DAYS,
            "count": len(stale),
            "size_bytes": sum(s.size_bytes or 0 for s in stale),
        },
        "errors": errors,
    }


def collect_report(
    root: Path,
    *,
    plugin_runner=None,
    plugin_which=None,
    install_home: Optional[Path] = None,
) -> dict:
    env_info = _environment_info(root, install_home=install_home)
    plugins_data = _check_plugins(
        root, runner=plugin_runner, which=plugin_which, install_home=install_home
    )
    skills_data = skills_mod.inspect_personal_skills()
    instructions_data = _check_instructions()
    sessions_data = _check_sessions()

    exe = session_cli._cli_executable()
    recommendations: List[dict] = []

    def _add(severity: str, label: str, summary: str, command: str = "") -> None:
        recommendations.append({
            "severity": severity,
            "label": label,
            "summary": summary,
            "command": command,
        })

    # Plugin issues
    if plugins_data.get("has_repo"):
        not_installed = [
            c for c in plugins_data["clients"]
            if c["detected"] and not c["installed"] and not c["error"]
        ]
        outdated = [
            c for c in plugins_data["clients"]
            if c["installed"] and not c["up_to_date"] and not c["source_conflict"] and not c.get("dev_clone_diff")
        ]
        conflicts = [c for c in plugins_data["clients"] if c.get("source_conflict")]
        if not_installed:
            names = " / ".join(c["label"] for c in not_installed)
            _add("info", "安装插件", f"检测到 {names} 尚未安装 devflow 插件", f"{exe} plugin install")
        if outdated:
            names = " / ".join(c["label"] for c in outdated)
            _add("warn", "更新插件", f"{names} 的 devflow 插件版本落后于仓库", f"{exe} plugin update")
        if conflicts:
            names = " / ".join(c["label"] for c in conflicts)
            _add("warn", "检查插件来源", f"{names} 的插件/市场来源与当前仓库不一致", f"{exe} plugin status")

    # Skill sync issues
    sk_sum = skills_data["summary"]
    if sk_sum["pending_sync"] or sk_sum["stale_links"]:
        _add(
            "warn",
            "同步个人 Skill",
            f"个人 Skill 待同步 {len(sk_sum['pending_sync'])} 项、过期软链 {len(sk_sum['stale_links'])} 项",
            f"{exe} skill sync --dry-run",
        )
    if sk_sum["conflicts"]:
        _add("warn", "排查 Skill 冲突", f"Claude 个人 Skill 存在同名冲突：{', '.join(sk_sum['conflicts'])}", f"{exe} skill list")
    if sk_sum["broken_links"]:
        _add("warn", "排查失效软链", f"Claude 存在失效外部 Skill 软链：{', '.join(sk_sum['broken_links'])}", f"{exe} skill list")

    # Instruction checks: only flag browser-routing drift when devflow plugin is installed somewhere
    any_devflow_installed = any(c.get("installed") for c in plugins_data["clients"])
    detected_agents = {c["agent"] for c in plugins_data["clients"] if c.get("detected")}
    if any_devflow_installed and instructions_data["drift"]:
        miss = [a for a in instructions_data["browser_routing_missing"] if not detected_agents or a in detected_agents]
        if miss:
            _add("info", "补齐规则引导", f"全局规则中 {' / '.join(miss)} 尚未配置 devflow browser-routing 引导")

    # Session issues
    dd = sessions_data["desktop_deleted"]
    if dd["count"]:
        _add(
            "warn",
            f"清理幽灵会话 ({dd['count']}条)",
            f"有 {dd['count']} 个已在 Claude Desktop 删除但本机仍有转录的会话（{format_size(dd['size_bytes'])}）",
            f"{exe} session purge --desktop-deleted --dry-run",
        )
    orph = sessions_data["orphans"]
    if orph["count"]:
        size_note = f"（{format_size(orph['size_bytes'])}）" if orph["size_bytes"] else ""
        _add(
            "warn",
            f"回收无主残留 ({orph['count']}项)",
            f"发现 {orph['count']} 项无主会话衍生物{size_note}",
            f"{exe} session gc --dry-run",
        )
    for bad in sessions_data["undefined_codex_providers"]:
        target = codex_provider.suggest_provider(bad) or (
            codex_provider.DEFAULT_PROVIDER
            if isinstance(getattr(codex_provider, "DEFAULT_PROVIDER", None), str)
            else "openai"
        )
        _add(
            "warn",
            "修复未定义服务商",
            f"存在 Codex 会话引用了未定义的服务商 {bad!r}",
            shlex.join([exe, "session", "set-provider", "--from-provider", bad, "--provider", target]),
        )
    stale = sessions_data["stale_sessions"]
    if stale["count"] >= 3 or (stale["count"] and stale["size_bytes"] >= 10 * 1024 * 1024):
        _add(
            "info",
            f"{stale['days']}天前旧会话 ({stale['count']}条)",
            f"有 {stale['count']} 个会话超过 {stale['days']} 天未更新（共 {format_size(stale['size_bytes'])}）",
            f"{exe} session list --older-than {stale['days']}d --sort size",
        )

    return {
        "healthy": not any(r["severity"] == "warn" for r in recommendations),
        "environment": env_info,
        "plugins": plugins_data,
        "skills": skills_data,
        "instructions": instructions_data,
        "sessions": sessions_data,
        "recommendations": recommendations,
    }


def render_report(report: dict, color=None) -> str:
    c = styler(color_enabled(color))
    ok = c("38;5;28", "✓")
    warn = c(ALERT_COLOR, "!")
    err = c(WARN_COLOR, "✗")
    dim_dot = c("2", "·")

    env = report.get("environment") or {}
    env_bits = [
        f"devflow-cli {env['version']}" if env.get("version") else "",
        f"Python {env['python']}" if env.get("python") else "",
        env.get("platform", ""),
        env.get("install_mode", ""),
    ]
    env_line = " · ".join(b for b in env_bits if b)
    lines = [c("1", "devflow-cli doctor — 跨 Agent 工作台健康体检")]
    if env_line:
        lines.append(c("2", env_line))
    lines.append(c("2", "─" * 76))

    # 1. Clients & plugins
    lines.append(c("1", "1. 客户端与插件"))
    installed_src = report["plugins"].get("installed_source")
    installed_src_short = _short_home(Path(installed_src)) if installed_src else "~/.devflow/source"
    for entry in report["plugins"]["clients"]:
        badge = agent_badge(entry["agent"], c, min_width=13)
        if not entry["detected"]:
            binary = entry["binary"]
            lines.append(f"  {dim_dot} {badge}  {c('2', f'未检测到 ({binary})')}")
            continue
        if entry.get("error"):
            lines.append(f"  {err} {badge}  {c(WARN_COLOR, '查询失败: ' + entry['error'])}")
        elif not report["plugins"]["has_repo"]:
            lines.append(f"  {ok} {badge}  {c('2', entry['path'])}")
        elif not entry["installed"]:
            repo_ver = entry["repo_version"]
            lines.append(f"  {dim_dot} {badge}  未安装插件  {c('2', f'(仓库 {repo_ver})')}")
        elif entry.get("dev_clone_diff"):
            ver = entry["installed_version"]
            lines.append(
                f"  {dim_dot} {badge}  已装 {ver}  "
                + c("2", f"(市场指向 {installed_src_short}；当前运行在开发仓库)")
            )
        elif entry.get("source_conflict"):
            lines.append(f"  {warn} {badge}  已装 {entry['installed_version']}  {c(ALERT_COLOR, '来源与当前仓库不一致')}")
        elif entry["up_to_date"]:
            lines.append(f"  {ok} {badge}  已装 {entry['installed_version']}  {c('2', '与仓库一致')}")
        else:
            lines.append(
                f"  {warn} {badge}  已装 {entry['installed_version']} → 仓库 {entry['repo_version']}  {c(ALERT_COLOR, '可更新')}"
            )

    # 2. Personal skills
    sk_sum = report["skills"]["summary"]
    lines.append("")
    lines.append(c("1", "2. 个人 Skill 同步"))
    sk_issues = (
        len(sk_sum["pending_sync"]) + len(sk_sum["stale_links"])
        + len(sk_sum["conflicts"]) + len(sk_sum["broken_links"])
    )
    mark = ok if sk_issues == 0 else warn
    lines.append(
        f"  {mark} 共 {sk_sum['total']} 个个人 skill（共享 {sk_sum['shared_count']}；"
        f"待同步 {len(sk_sum['pending_sync'])}、过期软链 {len(sk_sum['stale_links'])}、"
        f"冲突 {len(sk_sum['conflicts'])}、断链 {len(sk_sum['broken_links'])}）"
    )

    # 3. Global instructions
    inst = report["instructions"]
    lines.append("")
    lines.append(c("1", "3. 全局指令文件"))
    for item in inst["files"]:
        badge = agent_badge(item["agent"], c, min_width=13)
        if not item["exists"]:
            display_path = _short_home(Path(item["path"]))
            lines.append(f"  {dim_dot} {badge}  {c('2', '未创建  ' + display_path)}")
        else:
            shown_paths = ", ".join(_short_home(Path(p)) for p in item.get("paths") or [item["path"]])
            tags = []
            if not item.get("non_empty", True):
                tags.append("空文件")
            if item["has_browser_routing"]:
                tags.append("含 browser-routing")
            elif inst["drift"]:
                tags.append("未含 browser-routing")
            tag_str = f"  {c('2', '(' + ' · '.join(tags) + ')')}" if tags else ""
            st = ok if item.get("non_empty", True) else warn
            lines.append(f"  {st} {badge}  {shown_paths}{tag_str}")

    # 4. Sessions & disk
    sess = report["sessions"]
    lines.append("")
    lines.append(c("1", "4. 会话与磁盘健康度"))
    lines.append(
        f"  {ok} 总计 {sess['total_count']} 个活跃会话 · {format_size(sess['total_size_bytes'])}"
    )
    for agent_name in session_cli.AGENT_ORDER:
        info = sess["by_agent"].get(agent_name, {})
        badge = agent_badge(agent_name, c, min_width=13)
        if info.get("error"):
            lines.append(f"    {err} {badge}  {c(WARN_COLOR, info['error'])}")
        else:
            sub = f"（含 {info['subagents']} 个 subagent）" if info.get("subagents") else ""
            lines.append(
                f"    {c(agent_color(agent_name), '·')} {badge}  {info.get('count', 0)} 个会话 · "
                f"{format_size(info.get('size_bytes', 0))}{c('2', sub)}"
            )
    if sess["orphans"]["count"]:
        size_bit = f" · {format_size(sess['orphans']['size_bytes'])}" if sess["orphans"]["size_bytes"] else ""
        by_ag = sess["orphans"].get("by_agent") or {}
        ag_detail = ""
        if by_ag:
            parts = [f"{ag} {v['count']}" for ag, v in by_ag.items() if v.get("count")]
            if parts:
                ag_detail = f"（{' · '.join(parts)}）"
        lines.append(f"  {warn} 无主衍生物：{sess['orphans']['count']} 项{size_bit}{c('2', ag_detail)}")
    if sess["desktop_deleted"]["count"]:
        lines.append(
            f"  {warn} Claude Desktop 已删残留：{sess['desktop_deleted']['count']} 个 · "
            f"{format_size(sess['desktop_deleted']['size_bytes'])}"
        )
    if sess["undefined_codex_providers"]:
        lines.append(
            f"  {warn} 未定义的 Codex provider：{', '.join(sess['undefined_codex_providers'])}"
        )

    # 5. Recommendations / Quick commands
    recs = report["recommendations"]
    lines.append("")
    if not recs:
        lines.append(f"{ok} {c('1', '一切正常，当前无需清理或修复。')}")
    else:
        cmd_hints: List[SessionHint] = []
        notes_only: List[dict] = []
        for rec in recs:
            if rec.get("command"):
                kind = "diagnostic" if rec["severity"] == "warn" else "action"
                cmd_hints.append(SessionHint(kind, rec.get("label") or rec["summary"], command=rec["command"]))
            else:
                notes_only.append(rec)
        if cmd_hints:
            lines.extend(render_quick_commands(cmd_hints, c, width=terminal_width()))
        for rec in notes_only:
            prefix = warn if rec["severity"] == "warn" else c(CMD_COLOR, "·")
            lines.append(f"  {prefix} {c('2', rec['summary'])}")

    return "\n".join(lines)


def register(sub, formatter, cli_error, root: Path) -> None:
    global _CLI_ERROR
    _CLI_ERROR = cli_error

    def command_doctor(args) -> None:
        report = collect_report(root)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(render_report(report))
        if getattr(args, "strict", False) and not report["healthy"]:
            raise SystemExit(1)

    doc = sub.add_parser(
        "doctor",
        help="一站式检查三端插件、skill、规则与会话健康度",
        description="只读聚合检查 Claude Code / Codex / Antigravity 的插件状态、个人 Skill 同步、全局规则覆盖与会话磁盘健康度，并给出精准修复命令。",
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli doctor
  devflow-cli doctor --json
  devflow-cli doctor --strict   # 发现告警时返回退出码 1（适合脚本/CI 门禁）""",
    )
    doc.scenarios = [
        ("一站式体检三端插件、skill 和会话健康度", "doctor"),
    ]
    doc.add_argument("--json", action="store_true", help="输出结构化 JSON 体检报告")
    doc.add_argument("--strict", action="store_true", help="发现告警（healthy=false）时以退出码 1 结束")
    doc.set_defaults(func=command_doctor)
