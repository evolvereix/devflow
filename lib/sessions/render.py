"""按项目或按 Agent 展示会话、单会话详情，或输出供脚本消费的 JSON。"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Collection, List, Optional, Sequence, Tuple
from zlib import crc32

from .model import NO_PROFILE, SessionInfo, project_root

# 各 Agent 品牌主题色（取样自本机 macOS Dock 图标，支持 TrueColor 自动启用与 256 色回退）：
# - claude:      Claude App 珊瑚陶土橙 (#E5633A，色相 ~14°)
# - codex:       Codex 星云图标深靛紫 (#5B35D5，色相 ~254°)
# - antigravity: Antigravity 图标天穹亮蓝 (#1A88E8，色相 ~208°，与 Codex 靛紫拉开 46° 色相)
AGENT_THEME_TRUECOLOR = {
    "claude": "38;2;229;99;58",
    "codex": "38;2;91;53;213",
    "antigravity": "38;2;26;136;232",
}
AGENT_THEME_256 = {
    "claude": "38;5;166",
    "codex": "38;5;62",
    "antigravity": "38;5;33",
}
# 兼容外部引用（默认 256 色粗体码）
AGENT_THEME = {k: f"1;{v}" for k, v in AGENT_THEME_256.items()}
_VIS_COLOR = {
    "local-only": "38;5;244",
    "desktop+local": "38;5;31",
    "cloud+local": "38;5;29",
    "desktop-deleted": "38;5;160",
}
# 次级标签色保持克制，不与三端品牌色抢视觉重心
_PROFILE_COLORS = ("38;5;60", "38;5;97", "38;5;66")
_WARN_COLOR = "38;5;160"
_LARGE_SIZE_COLOR = "1;38;5;136"
_CMD_COLOR = "38;5;31"
# 跨模块共享的语义色令牌（供 doctor / skill list / session show 复用，保持全 CLI 视觉统一）
WARN_COLOR = _WARN_COLOR
ALERT_COLOR = _LARGE_SIZE_COLOR
CMD_COLOR = _CMD_COLOR
LARGE_SESSION_BYTES = 100 * 1024 * 1024
_RULE_WIDTH = 90


@dataclass(frozen=True)
class SessionHint:
    """页脚的一条上下文建议：diagnostic（异常/可回收信号）、action（当前筛选后续动作）、tip（探索提示）。"""

    kind: str
    summary: str
    command: str = ""
    commands: Tuple[str, ...] = ()

    @property
    def all_commands(self) -> Tuple[str, ...]:
        if self.commands:
            return self.commands
        return (self.command,) if self.command else ()


def styler(enabled: bool):
    if not enabled:
        return lambda code, text: text
    return lambda code, text: f"\033[{code}m{text}\033[0m" if code else text


def color_enabled(explicit=None) -> bool:
    if explicit is not None:
        return bool(explicit)
    # 遵循 no-color.org 与 force-color.org：NO_COLOR 优先级最高，其次 CLICOLOR_FORCE / FORCE_COLOR
    if os.environ.get("NO_COLOR"):
        return False
    for var in ("CLICOLOR_FORCE", "FORCE_COLOR"):
        val = os.environ.get(var, "").strip()
        if val and val != "0":
            return True
    return sys.stdout.isatty()


def terminal_width() -> Optional[int]:
    if not sys.stdout.isatty():
        return None
    return shutil.get_terminal_size((100, 24)).columns


def render_quick_commands(
    hints: Sequence[SessionHint],
    c,
    *,
    title: str = "快捷命令",
    width: Optional[int] = None,
    line_width: int = _RULE_WIDTH,
) -> List[str]:
    """统一渲染两列对齐的「快捷命令」面板（供 session list / show、doctor、skill list 共用）。"""
    rows: List[Tuple[str, str, Tuple[str, ...]]] = []
    for item in hints:
        cmds = item.all_commands
        if not cmds:
            continue
        if item.kind == "diagnostic":
            label_plain = f"! {item.summary}"
            label_styled = f"{c(_LARGE_SIZE_COLOR, '!')} {item.summary}"
        elif item.kind == "action":
            label_plain = item.summary
            label_styled = item.summary
        else:
            label_plain = item.summary
            label_styled = c("2", item.summary)
        rows.append((label_plain, label_styled, cmds))
    if not rows:
        return []
    out = [c("1", title)]
    col_w = min(max(_cell_width(lp) for lp, _, _ in rows), 26)
    cmd_limit = max(line_width, width - 1) if width is not None else None
    for label_plain, label_styled, cmds in rows:
        label_w = _cell_width(label_plain)
        first_cmd = cmds[0]
        fits_one_line = (
            len(cmds) == 1
            and label_w <= col_w
            and (cmd_limit is None or 2 + col_w + 2 + _cell_width(first_cmd) <= cmd_limit)
        )
        if fits_one_line:
            pad = " " * (col_w - label_w + 2)
            out.append(f"  {label_styled}{pad}{c(_CMD_COLOR, first_cmd)}")
        else:
            out.append(f"  {label_styled}")
            for cmd in cmds:
                out.append(f"    {c(_CMD_COLOR, cmd)}")
    return out


def truecolor_enabled() -> bool:
    ct = os.environ.get("COLORTERM", "").lower()
    if ct in ("truecolor", "24bit"):
        return True
    term_prog = os.environ.get("TERM_PROGRAM", "").lower()
    return term_prog in ("iterm.app", "ghostty", "wezterm", "warpterminal", "vscode", "hyper", "rio", "rex")


def agent_color(agent: str, *, bold: bool = True, truecolor: Optional[bool] = None) -> str:
    use_tc = truecolor_enabled() if truecolor is None else truecolor
    palette = AGENT_THEME_TRUECOLOR if use_tc else AGENT_THEME_256
    base = palette.get(agent, "")
    if not base:
        return "1" if bold else ""
    return f"1;{base}" if bold else base


def agent_badge(
    agent: str,
    c,
    min_width: int = 0,
    *,
    bold: bool = True,
    label: Optional[str] = None,
) -> str:
    raw = f"[{label or agent}]"
    pad = " " * max(min_width - len(raw), 0)
    return c(agent_color(agent, bold=bold), raw) + pad


def product_label(info: SessionInfo) -> str:
    """按各家真实产品名区分桌面端与 CLI（对齐 Homebrew 命名习惯）。

    - Claude：Desktop 可见为 `claude`，仅 CLI / Desktop 已删为 `claude-code`
    - OpenAI：Desktop/Cloud 可见为 `chatgpt`，仅 CLI 为 `codex`
    - Antigravity：Desktop 为 `antigravity`，IDE 为 `antigravity-ide`，CLI 为 `antigravity-cli`
    """
    if info.agent == "claude":
        return "claude" if info.visibility == "desktop+local" else "claude-code"
    if info.agent == "codex":
        return "chatgpt" if info.visibility in ("desktop+local", "cloud+local") else "codex"
    if info.agent == "antigravity":
        if info.surface == "ide":
            return "antigravity-ide"
        if info.surface == "cli" or info.visibility == "local-only":
            return "antigravity-cli"
        return "antigravity"
    return info.agent


def visibility_label(info: SessionInfo) -> str:
    """简洁统一的可见端标识：CLI / Desktop / Cloud / desktop-deleted。"""
    if info.visibility == "desktop-deleted":
        return "desktop-deleted"
    if info.visibility == "cloud+local":
        return "Cloud"
    if info.visibility == "desktop+local":
        return "Desktop"
    return "CLI"


def _cell_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _clamp(text: str, cells: Optional[int]) -> str:
    """按显示列数截断（超出加 …）；cells 为 None 时不截断。"""
    if cells is None or _cell_width(text) <= cells:
        return text
    if cells <= 0:
        return ""
    out, used = [], 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > cells - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def format_size(size_bytes) -> str:
    if size_bytes is None:
        return ""
    if size_bytes < 1024:
        return f"{size_bytes}B"
    if size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.0f}KB"
    if size_bytes < 1024 ** 3:
        return f"{size_bytes / 1024 ** 2:.1f}MB"
    return f"{size_bytes / 1024 ** 3:.2f}GB"


def _stamp_of(updated_at: Optional[float]) -> str:
    if updated_at is None:
        return "-- -- --:--"
    return time.strftime("%m-%d %H:%M", time.localtime(updated_at))


def _full_time(updated_at: Optional[float]) -> str:
    if updated_at is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(updated_at))


_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _short_home(path: Optional[Path], home: Path) -> str:
    if not path:
        return ""
    try:
        if path.is_relative_to(home):
            return str(Path("~") / path.relative_to(home))
    except ValueError:
        pass
    return str(path)


def _friendly_system_path(path: Path, home: Path) -> str:
    """将常见冗长 macOS 系统目录前缀折叠为简短可读别名。"""
    short = _short_home(path, home)
    parts = Path(short).parts
    # ~/Library/Application Support/<App>/... → ~/…/<App>/...
    if len(parts) >= 4 and parts[:3] == ("~", "Library", "Application Support"):
        return str(Path("~/…") / Path(*parts[3:]))
    # ~/Library/Mobile Documents/iCloud~<bundle>/... → iCloud/<app>/...
    if len(parts) >= 4 and parts[:3] == ("~", "Library", "Mobile Documents"):
        container = parts[3]
        rest = parts[4:]
        if container.lower() == "com~apple~clouddocs":
            base = Path("iCloud")
        elif container.lower().startswith("icloud~"):
            segs = [s for s in container.split("~")[1:] if s.lower() not in ("com", "org", "net", "io", "inc", "app")]
            app_label = segs[0] if segs else container
            base = Path("iCloud") / app_label
        else:
            base = Path("iCloud") / container
        return str(base / Path(*rest)) if rest else str(base)
    return short


def _compact_path_text(text: str, max_cells: Optional[int]) -> str:
    """路径超宽时优先做中间省略（保留头与尾段），绝不把最有信息量的末尾目录砍掉。"""
    if max_cells is None or _cell_width(text) <= max_cells:
        return text
    if max_cells <= 3:
        return _clamp(text, max_cells)
    parts = [p for p in text.split("/") if p]
    leading_slash = text.startswith("/")
    if len(parts) <= 2:
        return _clamp(text, max_cells)
    head = ("/" + parts[0]) if leading_slash else parts[0]
    # 尝试从末尾保留尽可能多的尾段
    for keep_tail in range(len(parts) - 1, 0, -1):
        tail = "/".join(parts[-keep_tail:])
        candidate = f"{head}/…/{tail}"
        if _cell_width(candidate) <= max_cells:
            return candidate
    # 连 head/…/last 都超宽时，只保留 …/last 再兜底截断
    short_tail = f"…/{parts[-1]}"
    if _cell_width(short_tail) <= max_cells:
        return short_tail
    return _clamp(short_tail, max_cells)


def _plural(count: int, singular: str, plural: Optional[str] = None) -> str:
    word = singular if count == 1 else (plural or singular + "s")
    return f"{count} {word}"


def _display_group(root: Optional[Path], home: Path) -> tuple[tuple, str, str, bool]:
    """将项目根目录映射为 (分组键, 显示名, 精简路径提示, 是否为合并临时工作区)。

    - Claude Desktop `scratch-workspaces/*` 归并到「Claude Scratch」
    - Codex Desktop 无项目目录 `.../Codex/YYYY-MM-DD/<slug>` 归并到「Codex Scratch」
    - 普通项目展示项目名 + 父目录（避免重复尾段目录名）
    """
    if root is None:
        return ("unknown", ""), "No Project", "", False
    parts = root.parts
    # Claude Desktop 临时工作区：.../Library/Application Support/Claude/scratch-workspaces/<org>/<scratch-*>
    for idx in range(len(parts) - 2):
        if parts[idx : idx + 2] == ("Claude", "scratch-workspaces"):
            return ("scratch", "claude"), "Claude Scratch", "~/…/Claude/scratch-workspaces", True
    # Codex Desktop 无项目工作目录：.../<Codex>/<YYYY-MM-DD>/<slug>
    if len(parts) >= 3 and _DATE_DIR_RE.match(parts[-2]) and parts[-3].lower() == "codex":
        codex_root = root.parents[1]
        return ("scratch", "codex", str(codex_root)), "Codex Scratch", _friendly_system_path(codex_root, home), True

    name = root.name or str(root)
    parent = root.parent
    if parent == root or root == home:
        path_hint = ""
    else:
        path_hint = _friendly_system_path(parent, home)
    return ("project", str(root)), name, path_hint, False


def is_virtual_project(root: Optional[Path], home: Optional[Path] = None) -> bool:
    """判断项目根目录是否属于虚拟分组（无项目目录 / Claude 或 Codex 临时工作区）。"""
    key, _, _, is_scratch = _display_group(root, home or Path.home())
    return is_scratch or key[0] == "unknown"


def _project_label(root: Optional[Path], home: Path) -> tuple[str, str]:
    _, name, path_hint, _ = _display_group(root, home)
    return name, path_hint


def _format_size_styled(size_bytes: Optional[int], c) -> tuple[str, str]:
    raw = format_size(size_bytes)
    if not raw:
        return "", ""
    style = _LARGE_SIZE_COLOR if (size_bytes or 0) >= LARGE_SESSION_BYTES else "2"
    return raw, c(style, raw)


def render_text(
    sessions: List[SessionInfo],
    color=None,
    width: Optional[int] = None,
    orphans: Optional[tuple] = None,
    verbose: bool = False,
    list_flags: Sequence[str] = (),
    include_subagents: bool = False,
    group_by: str = "project",
    sort_by: str = "time",
    hints: Optional[Sequence[SessionHint]] = None,
    undefined_providers: Collection[str] = (),
) -> str:
    tty = sys.stdout.isatty()
    use_color = color_enabled(color)
    if width is None and tty:
        width = shutil.get_terminal_size().columns
    c = styler(use_color)
    home = Path.home()
    indent = " " * (2 if width is not None and width < 64 else 15)
    line_width = min(max(width - 1, 40), _RULE_WIDTH) if width is not None else _RULE_WIDTH
    rule = "─" * line_width
    roots = {cwd: project_root(cwd) for cwd in {session.cwd for session in sessions}}

    def _item_sort_key(item: SessionInfo):
        if sort_by == "size":
            return (-(item.size_bytes or 0), -(item.updated_at or 0), item.session_id)
        return (-(item.updated_at or 0), item.session_id)

    sorted_sessions = sorted(sessions, key=_item_sort_key)
    agents = sorted({info.agent for info in sessions})
    badge_width = max((len(f"[{product_label(info)}]") for info in sessions), default=0)

    grouped: dict = {}
    group_meta: dict = {}
    if group_by == "agent":
        for info in sorted_sessions:
            grouped.setdefault(info.agent, []).append(info)
    else:
        for info in sorted_sessions:
            gkey, gname, gpath, is_merged = _display_group(roots[info.cwd], home)
            grouped.setdefault(gkey, []).append(info)
            group_meta.setdefault(gkey, (gname, gpath, is_merged))

    if sort_by == "size":
        group_items = sorted(
            grouped.items(),
            key=lambda kv: (-sum(s.size_bytes or 0 for s in kv[1]), str(kv[0] or "")),
        )
    else:
        group_items = list(grouped.items())

    shown_subagents = sum(1 for info in sessions if info.is_subagent)
    shown_mains = len(sessions) - shown_subagents
    folded_subagents = 0 if include_subagents else sum(info.subagent_count for info in sessions)
    folded_priors = sum(len(info.prior_session_ids) for info in sessions)
    total_bytes = sum(info.size_bytes or 0 for info in sessions)
    total_size_str = format_size(total_bytes) if sessions else ""

    # 顶部总览用简洁英文标签；页脚汇总保留中文表述
    if include_subagents and shown_subagents:
        if shown_mains:
            header_total = f"{_plural(shown_mains, 'session')} + {_plural(shown_subagents, 'subagent')}"
            total_label = f"{shown_mains} 个主会话 + {shown_subagents} 个 subagent"
        else:
            header_total = _plural(shown_subagents, "subagent")
            total_label = f"{shown_subagents} 个 subagent"
        if folded_priors:
            header_total += f" ({_plural(folded_priors, 'snapshot')})"
            total_label += f"（含 {folded_priors} 个历史快照）"
    else:
        en_folded = []
        zh_folded = []
        if folded_subagents:
            en_folded.append(_plural(folded_subagents, "subagent"))
            zh_folded.append(f"{folded_subagents} 个 subagent")
        if folded_priors:
            en_folded.append(_plural(folded_priors, "snapshot"))
            zh_folded.append(f"{folded_priors} 个历史快照")
        header_total = _plural(len(sessions), "session") + (f" ({', '.join(en_folded)})" if en_folded else "")
        total_label = f"{len(sessions)} 个会话" + (f"（含 {'、'.join(zh_folded)}）" if zh_folded else "")

    project_count = len({_display_group(roots[s.cwd], home)[0] for s in sessions})
    lines: List[str] = []
    if group_items:
        colored_agents = " / ".join(c(agent_color(a), a) for a in agents)
        header_parts = [colored_agents, _plural(project_count, "project"), header_total]
        if total_size_str:
            header_parts.append(total_size_str)
        lines.extend([" · ".join(header_parts), ""])

    def _render_children(parent_key, children_map, rendered: set, prefix: str = "") -> None:
        kids = [child for child in (children_map.get(parent_key) or ()) if id(child) not in rendered]
        for index, child in enumerate(kids):
            rendered.add(id(child))
            is_last = index == len(kids) - 1
            branch = "└─ " if is_last else "├─ "
            cont = "   " if is_last else "│  "
            stamp = _stamp_of(child.updated_at)
            title = child.title or child.head or "subagent"
            lead = prefix + branch + stamp + "  "
            size_raw, size_styled = _format_size_styled(child.size_bytes, c)
            size_gap = (len(size_raw) + 2) if size_raw else 0
            title_cells = None if width is None else width - len(indent) - _cell_width(lead) - size_gap
            clamped_title = _clamp(title, title_cells)
            suffix = ("  " + size_styled) if size_styled else ""
            lines.append(indent + c("2", lead) + clamped_title + suffix)

            sub_parts = [
                c(_VIS_COLOR[child.visibility], visibility_label(child)),
                c("2", child.session_id),
            ]
            if child.subagent_count:
                sub_parts.append(c("2", _plural(child.subagent_count, "subagent")))
            if child.archived:
                sub_parts.append(c("2", "[archived]"))
            lines.append(indent + c("2", prefix + cont) + c("2", " · ").join(sub_parts))
            if verbose:
                preview_cells = None if width is None else width - len(indent) - _cell_width(prefix + cont) - 6
                for label, value in (("开头", child.head), ("结尾", child.tail)):
                    if value:
                        lines.append(
                            indent + c("2", prefix + cont + label) + "  " + _clamp(value, preview_cells)
                        )
            _render_children((child.agent, child.session_id), children_map, rendered, prefix + cont)

    for key, group in group_items:
        g_subs = sum(1 for info in group if info.is_subagent) if include_subagents else 0
        g_mains = len(group) - g_subs
        g_size = format_size(sum(info.size_bytes or 0 for info in group))
        if g_subs and g_mains:
            count_text = f"{_plural(g_mains, 'session')} + {_plural(g_subs, 'subagent')}"
        elif g_subs:
            count_text = _plural(g_subs, "subagent")
        else:
            count_text = _plural(len(group), "session")
        right_meta = count_text + (f" · {g_size}" if g_size else "")
        is_merged_group = False

        if group_by == "agent":
            if width is not None:
                gap = max(2, line_width - _cell_width(key) - _cell_width(right_meta))
                lines.append(c(agent_color(key), key) + (" " * gap) + c("2", right_meta))
            else:
                lines.append(c(agent_color(key), key) + c("2", " · " + right_meta))
        else:
            name, path_hint, is_merged_group = group_meta[key]
            if width is not None:
                # 标题行严格对齐到 line_width，右侧统计信息与下方体积右对齐
                right_w = _cell_width(right_meta)
                left_budget = max(8, line_width - right_w - 2)
                clamped_name = _clamp(name, left_budget)
                name_w = _cell_width(clamped_name)
                path_budget = left_budget - name_w - 2
                shown_path = _compact_path_text(path_hint, path_budget) if path_hint and path_budget >= 6 else ""
                left_plain_w = name_w + (2 + _cell_width(shown_path) if shown_path else 0)
                gap = max(2, line_width - left_plain_w - right_w)
                left_styled = c("1", clamped_name) + (c("2", "  " + shown_path) if shown_path else "")
                lines.append(left_styled + (" " * gap) + c("2", right_meta))
            else:
                left_styled = c("1", name) + (c("2", "  " + path_hint) if path_hint else "")
                lines.append(left_styled + c("2", " · " + right_meta))
        lines.append(c("2", rule))

        group_ids = {(info.agent, info.session_id) for info in group}
        children_in_group: dict = {}
        top_level = []
        for info in group:
            if info.is_subagent and info.parent_id and (info.agent, info.parent_id) in group_ids:
                children_in_group.setdefault((info.agent, info.parent_id), []).append(info)
            else:
                top_level.append(info)

        rendered: set = set()

        def _render_top(info: SessionInfo) -> None:
            if id(info) in rendered:
                return
            rendered.add(id(info))
            stamp = _stamp_of(info.updated_at)
            fallback_title = "subagent" if info.is_subagent else "无标题"
            title = info.title or info.head or fallback_title
            size_raw, size_styled = _format_size_styled(info.size_bytes, c)

            # 第 1 行：时间 + [产品品牌色 Badge] + 粗体标题 + 右侧体积
            # 可见性联动：仅 CLI（local-only / desktop-deleted）徽标去粗体，Desktop / Cloud 加粗突出
            lead_plain_w = 2 + len(stamp) + 2
            if group_by != "agent":
                badge_bold = info.visibility in ("desktop+local", "cloud+local")
                badge_str = (
                    agent_badge(
                        info.agent,
                        c,
                        min_width=badge_width,
                        bold=badge_bold,
                        label=product_label(info),
                    )
                    + "  "
                )
                lead_plain_w += badge_width + 2
            else:
                badge_str = ""

            if width is not None:
                target_w = line_width
                size_reserve = (len(size_raw) + 2) if size_raw else 0
                avail_title = max(8, target_w - lead_plain_w - size_reserve)
                clamped_title = _clamp(title, avail_title)
                used = lead_plain_w + _cell_width(clamped_title)
                if size_raw:
                    gap = max(2, target_w - used - len(size_raw))
                    title_line = f"  {c('2', stamp)}  {badge_str}{c('1', clamped_title)}{' ' * gap}{size_styled}"
                else:
                    title_line = f"  {c('2', stamp)}  {badge_str}{c('1', clamped_title)}"
            else:
                tail_size = f"  {size_styled}" if size_styled else ""
                title_line = f"  {c('2', stamp)}  {badge_str}{c('1', title)}{tail_size}"
            lines.append(title_line)

            # 第 2 行：左侧仅放定位信息（UUID；--group-by agent 时补产品名与项目名），
            # 右侧放状态/数量标记（Cloud / desktop-deleted / subagent / 历史快照 / [archived]），
            # 在 TTY 宽屏下与第 1 行体积右对齐，消除重复的 Desktop / CLI 字样。
            left_parts: List[tuple[str, str]] = []
            if group_by == "agent":
                prod = product_label(info)
                proj_name, _ = _project_label(roots[info.cwd], home)
                left_parts.append((prod, c(agent_color(info.agent, bold=info.visibility in ("desktop+local", "cloud+local")), prod)))
                left_parts.append((info.session_id, c("2", info.session_id)))
                left_parts.append((proj_name, c("2", proj_name)))
            else:
                left_parts.append((info.session_id, c("2", info.session_id)))

            right_parts: List[tuple[str, str]] = []
            if info.subagent_count:
                txt = _plural(info.subagent_count, "subagent")
                right_parts.append((txt, c("2", txt)))
            if info.prior_session_ids:
                txt = _plural(len(info.prior_session_ids), "snapshot")
                right_parts.append((txt, c("2", txt)))
            if info.is_subagent:
                tag = f"[subagent ← {info.parent_id[:8]}]" if info.parent_id else "[subagent]"
                right_parts.append((tag, c("2", tag)))
            if info.visibility == "cloud+local":
                right_parts.append(("Cloud", c(_VIS_COLOR["cloud+local"], "Cloud")))
            elif info.visibility == "desktop-deleted":
                right_parts.append(("desktop-deleted", c(_VIS_COLOR["desktop-deleted"], "desktop-deleted")))
            if info.archived:
                right_parts.append(("[archived]", c("2", "[archived]")))

            sep_plain = " · "
            sep_styled = c("2", sep_plain)
            left_plain = sep_plain.join(p for p, _ in left_parts)
            left_styled = sep_styled.join(s for _, s in left_parts)
            if right_parts:
                right_plain = sep_plain.join(p for p, _ in right_parts)
                right_styled = sep_styled.join(s for _, s in right_parts)
                if width is not None:
                    used = len(indent) + _cell_width(left_plain) + _cell_width(right_plain)
                    gap = max(2, line_width - used)
                    lines.append(indent + left_styled + (" " * gap) + right_styled)
                else:
                    lines.append(indent + left_styled + sep_styled + right_styled)
            else:
                lines.append(indent + left_styled)

            # 第 3 行（Codex 独有）：仅在存在 profile 或 model_provider 时单独一行展示，绝不截断
            profile, source = info.display_profile()
            if info.agent == "codex":
                codex_parts = []
                if profile != NO_PROFILE:
                    p_style = _PROFILE_COLORS[crc32(profile.encode()) % len(_PROFILE_COLORS)]
                    codex_parts.append(c("2", "profile:") + " " + c(p_style, profile))
                if info.model_provider:
                    if info.model_provider in undefined_providers:
                        codex_parts.append(
                            c("2", "provider:") + " " + c(_WARN_COLOR, f"{info.model_provider} [未定义]")
                        )
                    else:
                        codex_parts.append(c("2", "provider:") + " " + info.model_provider)
                if codex_parts:
                    lines.append(indent + c("2", " · ").join(codex_parts))

            if verbose:
                if is_merged_group and info.cwd:
                    lines.append(
                        indent + c("2", "目录") + "    "
                        + _compact_path_text(_short_home(Path(info.cwd), home), None if width is None else line_width - len(indent) - 8)
                    )
                if info.is_subagent and info.parent_id:
                    lines.append(
                        indent + c("2", "父会话") + "  "
                        + _clamp(info.parent_id, None if width is None else width - len(indent) - 8)
                    )
                if info.prior_session_ids:
                    lines.append(indent + c("2", "历史快照") + "  " + ", ".join(info.prior_session_ids))
                if source:
                    lines.append(indent + _clamp("配置来源  " + source, None if width is None else width - len(indent)))
                preview_cells = None if width is None else width - len(indent) - 6
                for label, value in (("开头", info.head), ("结尾", info.tail)):
                    if value:
                        lines.append(indent + c("2", label) + "  " + _clamp(value, preview_cells))
            _render_children((info.agent, info.session_id), children_in_group, rendered)
            lines.append("")

        for info in top_level:
            _render_top(info)
        # 若损坏数据中存在 parent_id 环，兜底按顶层输出，不丢弃也不无限递归
        for info in group:
            _render_top(info)

    # 页脚：汇总统计 + 智能建议
    footer: List[str] = []
    if lines:
        footer.append(c("2", "─" * line_width))
    if (folded_subagents or folded_priors) and not (include_subagents and shown_subagents):
        parts = []
        if folded_subagents:
            parts.append(f"{folded_subagents} 个 subagent")
        if folded_priors:
            parts.append(f"{folded_priors} 个历史快照")
        hint = "，加 --include-subagents 展开" if folded_subagents else ""
        detail_bits = []
        if len(agents) > 1:
            per_agent = " · ".join(
                f"{a} {sum(1 for s in sessions if s.agent == a)}" for a in agents
            )
            detail_bits.append(per_agent)
        detail_bits.append(f"已折叠 {'、'.join(parts)}{hint}")
        size_bit = f" · {total_size_str}" if total_size_str else ""
        summary_count = f"共 {len(sessions)} 个会话{size_bit}（{'；'.join(detail_bits)}）"
    else:
        size_bit = f" · {total_size_str}" if total_size_str else ""
        if len(agents) > 1:
            per_agent = " · ".join(
                f"{a} {sum(1 for s in sessions if s.agent == a)}" for a in agents
            )
            summary_count = f"共 {total_label}{size_bit}（{per_agent}）"
        else:
            summary_count = f"共 {total_label}{size_bit}"

    if list_flags:
        footer.append(c("2", f"当前筛选：{shlex.join(list_flags)} · {summary_count}"))
    elif sessions:
        footer.append(c("2", summary_count))

    if hints is not None:
        if hints:
            quick_lines = render_quick_commands(hints, c, width=width, line_width=line_width)
            if quick_lines:
                footer.append("")
                footer.extend(quick_lines)
    else:
        # 兼容直接调用 render_text() 且未传入 hints 的旧调用方
        if orphans and orphans[0]:
            size_note = f" · {format_size(orphans[1])}" if orphans[1] else ""
            footer.append(
                c("2", f"无主衍生物 {orphans[0]} 项{size_note} → session gc --dry-run")
            )

    if not lines:
        return "\n".join(["no sessions found"] + footer)
    return "\n".join(lines + footer)


def render_session_detail(
    info: SessionInfo,
    *,
    children: Sequence[SessionInfo] = (),
    parent: Optional[SessionInfo] = None,
    resume_command: str = "",
    resume_hint: str = "",
    purge_command: str = "",
    set_provider_command: str = "",
    provider_defined: Optional[bool] = None,
    color=None,
) -> str:
    """渲染单会话完整详情（供 `session show` 使用）。"""
    c = styler(color_enabled(color))
    home = Path.home()
    root = project_root(info.cwd)
    title = info.title or info.head or ("subagent" if info.is_subagent else "无标题")
    prod = product_label(info)
    lines = [
        f"{agent_badge(info.agent, c, label=prod)} {c('1', title)}",
        c("2", "─" * 72),
    ]

    def _kv(label: str, value: str) -> None:
        if value:
            pad = " " * max(10 - _cell_width(label), 1)
            lines.append(f"  {c('2', label)}{pad}{value}")

    _kv("会话 ID", info.session_id)
    _kv("客户端", c(agent_color(info.agent), prod) + (c("2", f" ({info.agent})") if prod != info.agent else ""))
    _kv("可见端", c(_VIS_COLOR[info.visibility], visibility_label(info)) + (" · [archived]" if info.archived else ""))
    _kv("更新时间", _full_time(info.updated_at))
    if info.size_bytes is not None:
        _kv("占用体积", _format_size_styled(info.size_bytes, c)[1])
    if root:
        proj_name, proj_path = _project_label(root, home)
        _kv("所属项目", f"{proj_name}  {c('2', proj_path)}")
    if info.cwd and (not root or Path(info.cwd) != root):
        _kv("工作目录", _short_home(Path(info.cwd), home))
    if info.path:
        _kv("存储路径", _short_home(info.path, home))

    profile, source = info.display_profile()
    if info.agent == "codex":
        if profile != NO_PROFILE:
            p_style = _PROFILE_COLORS[crc32(profile.encode()) % len(_PROFILE_COLORS)]
            src_note = f"  {c('2', f'({source})')}" if source else ""
            _kv("Profile", c(p_style, profile) + src_note)
        if info.model_provider:
            if provider_defined is False:
                _kv("Provider", c(_WARN_COLOR, f"{info.model_provider} [当前配置未定义]"))
            else:
                _kv("Provider", info.model_provider)

    if info.is_subagent:
        if parent:
            _kv("父会话", f"{parent.session_id}  {c('2', parent.title or parent.head or '')}")
        elif info.parent_id:
            _kv("父会话", f"{info.parent_id}  {c('2', '(已不存在)')}")

    if children:
        lines.append("")
        lines.append(c("1", f"关联 Subagent（{len(children)}）"))
        for idx, child in enumerate(children):
            branch = "└─" if idx == len(children) - 1 else "├─"
            ctitle = child.title or child.head or "subagent"
            csize = format_size(child.size_bytes)
            lines.append(
                f"  {c('2', branch)} {ctitle}  {c('2', csize)}"
            )
            lines.append(
                f"     {c('2', child.session_id)} · {c(_VIS_COLOR[child.visibility], visibility_label(child))}"
            )
    elif info.subagent_ids:
        lines.append("")
        lines.append(c("1", f"关联 Subagent（{len(info.subagent_ids)}）"))
        for sid in info.subagent_ids:
            lines.append(f"  · {sid}")

    if info.prior_session_ids:
        lines.append("")
        lines.append(c("1", f"历史快照（{len(info.prior_session_ids)}）"))
        for pid in info.prior_session_ids:
            lines.append(f"  · {pid}")

    if info.head or info.tail:
        lines.append("")
        lines.append(c("1", "消息预览"))
        if info.head:
            lines.append(f"  {c('2', '开头')}  {info.head}")
        if info.tail and info.tail != info.head:
            lines.append(f"  {c('2', '结尾')}  {info.tail}")

    detail_hints: List[SessionHint] = []
    if set_provider_command:
        detail_hints.append(SessionHint("diagnostic", "修复未定义服务商", command=set_provider_command))
    if resume_command:
        detail_hints.append(SessionHint("action", "恢复会话", command=resume_command))
    if purge_command:
        detail_hints.append(SessionHint("tip", "预览删除", command=purge_command))
    if detail_hints:
        lines.append("")
        lines.extend(render_quick_commands(detail_hints, c, width=terminal_width()))
        if resume_hint:
            lines.append(f"  {c('2', '提示：' + resume_hint)}")

    return "\n".join(lines)


def session_to_dict(s: SessionInfo) -> dict:
    return {
        "agent": s.agent,
        "product": product_label(s),
        "session_id": s.session_id,
        "updated_at": s.updated_at,
        "title": s.title,
        "cwd": s.cwd,
        "profile": s.display_profile()[0],
        "provider": s.model_provider or None,
        "surface": s.surface or None,
        "visibility": s.visibility,
        "visibility_label": visibility_label(s),
        "path": str(s.path) if s.path else None,
        "size_bytes": s.size_bytes,
        "head": s.head,
        "tail": s.tail,
        "archived": s.archived,
        "desktop_title": s.desktop_title,
        "is_subagent": s.is_subagent,
        "parent_id": s.parent_id,
        "subagent_count": s.subagent_count,
        "subagent_ids": list(s.subagent_ids),
        "prior_session_count": len(s.prior_session_ids),
        "prior_session_ids": list(s.prior_session_ids),
    }


def render_json(sessions: List[SessionInfo]) -> str:
    payload = [
        session_to_dict(s)
        for s in sorted(sessions, key=lambda s: (s.agent, -(s.updated_at or 0)))
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)
