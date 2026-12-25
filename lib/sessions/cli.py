"""session 子命令的 argparse 挂载与 handler。

由 bin/devflow-cli 的 build_parser() 调用 register()；错误类型由宿主注入，
保证 `error: ...` 的出错口径与其它子命令一致。
"""
from __future__ import annotations

import argparse
import inspect
import json
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

from . import antigravity as antigravity_provider
from . import claude as claude_provider
from . import codex as codex_provider
from . import gc as gc_domain
from .model import NO_PROFILE, SessionInfo, is_uuid, project_root, whole_sessions
from .render import (
    LARGE_SESSION_BYTES,
    SessionHint,
    format_size,
    is_virtual_project,
    product_label,
    render_json,
    render_session_detail,
    render_text,
    session_to_dict,
)

_CLI_ERROR = RuntimeError

_SQLITE_HINT = (
    "another process may be updating the session store —"
    " wait a few seconds and rerun; if it persists, quit that app (see `warning:` lines)"
)
_STALE_DAYS = 30
_LARGE_TOTAL_BYTES = 200 * 1024 * 1024
_DESTRUCTIVE_MIN_PREFIX = 8


def _sqlite_error(exc: sqlite3.Error):
    return _CLI_ERROR(f"cannot read the session store (SQLite: {exc}); {_SQLITE_HINT}")


PROVIDERS = {
    "codex": codex_provider,
    "claude": claude_provider,
    "antigravity": antigravity_provider,
}
AGENT_ORDER = ("codex", "claude", "antigravity")
VISIBILITIES = ("local-only", "desktop+local", "cloud+local", "desktop-deleted")
VISIBILITY_ALIASES = {
    "cli": "local-only",
    "desktop": "desktop+local",
    "cloud": "cloud+local",
    "desktop-deleted": "desktop-deleted",
    "local-only": "local-only",
    "desktop+local": "desktop+local",
    "cloud+local": "cloud+local",
}
VISIBILITY_CHOICES = ("cli", "desktop", "cloud", "desktop-deleted", "local-only", "desktop+local", "cloud+local")
REFRESH_APPS = ("chatgpt", "claude-desktop", "antigravity")
_SESSION_FILTERS = {
    "project": {
        "metavar": "NAME_OR_PATH", "action": "append",
        "help": "按项目筛选：项目名或完整根路径（精确匹配，可重复取并集）",
    },
    "profile": {"help": "按 Codex profile 筛选（精确匹配；无 profile 用 -）"},
    "model_provider": {"metavar": "PROVIDER", "help": "按 Codex 保存的模型服务商筛选，例如 openai"},
    "visibility": {
        "choices": VISIBILITY_CHOICES, "metavar": "VISIBILITY",
        "help": "按可见端筛选：cli / desktop / cloud / desktop-deleted（兼容 local-only / desktop+local / cloud+local）",
    },
    "since": {"metavar": "AGE", "help": "只看最近 Nd/Nh/Nm 内更新过的会话，例如 7d"},
    "older_than": {"metavar": "AGE", "help": "只看超过 Nd/Nh/Nm 未更新的旧会话，例如 30d"},
    "query": {"metavar": "TEXT", "help": "按标题、首尾预览、路径或会话 ID 模糊筛选（不区分大小写）"},
    "limit": {"type": int, "metavar": "N", "help": "每个 Agent 最多取 N 个匹配会话"},
}


def _filter_flag(name, command=None):
    # 按 provider 筛选：list / purge 里叫 --provider；set-provider 自己的 --provider 是改写目标，
    # 所以筛选条件在那里叫 --from-provider。dest 统一是 model_provider，避免和目标参数撞名。
    if name == "model_provider":
        return "--from-provider" if command == "set-provider" else "--provider"
    return "--" + name.replace("_", "-")


def _add_session_filters(parser, command=None, *, exclude=()):
    for name, options in _SESSION_FILTERS.items():
        if name in exclude:
            continue
        flags = (_filter_flag(name, command),)
        if name == "query":
            flags = ("-q", "--query")
        parser.add_argument(*flags, dest=name, **options)


class _SingleAgent(argparse.Action):
    """只接受单个 Agent：重复给出不同的值时报错，不默默取最后一个。"""

    def __call__(self, parser, namespace, value, option_string=None):
        current = getattr(namespace, self.dest, None)
        if current is not None and current != value:
            parser.error(f"{option_string} given twice ({current}, {value}); specify only one agent")
        setattr(namespace, self.dest, value)


def _add_agent_option(parser, help_text, action="append"):
    repeat = "可重复；" if action == "append" else ""
    parser.add_argument(
        "--agent", action=action, choices=AGENT_ORDER, metavar="AGENT",
        help=f"{help_text}。{repeat}取值：{' / '.join(AGENT_ORDER)}",
    )


def _session_filters(args):
    return {name: getattr(args, name) for name in _SESSION_FILTERS if getattr(args, name, None) is not None}


def _filter_values(value) -> list:
    """筛选值统一成列表：--project 可重复（argparse append 给的是列表），其余是单值。
    完全相同的重复值只留一个。"""
    if isinstance(value, (list, tuple)):
        return list(dict.fromkeys(value))
    return [value]


def _filter_flags(filters, command):
    flags = []
    for name, value in filters.items():
        flag = _filter_flag(name, command)
        for item in _filter_values(value):
            item = str(item)
            if item.startswith("-"):
                flags.append(f"{flag}={item}")
            else:
                flags.extend((flag, item))
    return flags


_DEEPLINK_RE = re.compile(
    r"^codex://threads/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?$",
    re.IGNORECASE,
)
_SHORT_HEX_RE = re.compile(r"^[0-9a-f][0-9a-f-]{3,34}$", re.IGNORECASE)
_CLAUDE_SUBAGENT_RE = re.compile(r"^agent-[a-zA-Z0-9_-]+$")


def normalize_session_id(raw: str):
    """接受裸 id 或 deeplink；返回 (session_id, agent 提示或 None)。

    codex://threads/<uuid> 是 ChatGPT Desktop 里 codex thread 的分享/跳转链接，
    直接粘过来即可用。
    """
    match = _DEEPLINK_RE.match(raw.strip())
    if match:
        return match.group(1).lower(), "codex"
    return raw.strip(), None


_SINCE_RE = re.compile(r"^(\d+)([dhm])$")
_SINCE_UNITS = {"d": 86400, "h": 3600, "m": 60}


def _parse_since(raw: str, flag: str = "--since") -> float:
    """Nd/Nh/Nm → 截止时间戳（unix 秒）。list/purge --since/--older-than 与 gc --older-than 共用。"""
    match = _SINCE_RE.match(raw)
    if not match or int(match.group(1)) <= 0:
        raise _CLI_ERROR(f"{flag} expects a positive duration (Nd / Nh / Nm), e.g. 7d")
    return time.time() - int(match.group(1)) * _SINCE_UNITS[match.group(2)]


def _validate_preview_chars(value: int) -> int:
    if value < 0:
        raise _CLI_ERROR(f"--preview-chars must be a non-negative integer, got {value}")
    return value


def _selected_agents(args) -> List[str]:
    agent = getattr(args, "agent", None)
    if isinstance(agent, str):
        return [agent]
    return [name for name in AGENT_ORDER if not agent or name in agent]


def _candidate_agents(session_id: str) -> List[str]:
    return list(AGENT_ORDER) if is_uuid(session_id) else []


def _detect_owner(sid: str, hint) -> List[str]:
    candidates = [hint] if hint else _candidate_agents(sid)
    owners = [name for name in candidates if PROVIDERS[name].owns_session(sid)]
    if owners:
        return owners
    # 本地都没有：若这是条 ChatGPT 云端对话，报明确指引而不是含糊的 not found
    if is_uuid(sid) and codex_provider.is_cloud_chat(sid):
        raise _CLI_ERROR(
            "these are cloud ChatGPT chats — deleting the local cache row would just "
            "re-sync back; delete them in the ChatGPT app or chatgpt.com, then run "
            "`session refresh --app chatgpt --restart-app` to refresh the desktop list"
        )
    return []


def _discover_for_prefix(
    agents: List[str], *, preview_chars: int = 0, strict: bool = True
) -> List[SessionInfo]:
    """短前缀解析时统一扫描候选 Agent 的全量会话（含归档与 subagent）。

    strict=True（默认）时采用 fail-closed：任何一个候选存储不可读都立即报错，
    绝不把「漏扫了另一个客户端」误判成「唯一命中」。
    """
    found: List[SessionInfo] = []
    for name in agents:
        provider = PROVIDERS[name]
        try:
            sig = inspect.signature(provider.discover)
            kwargs = {}
            if "preview_chars" in sig.parameters:
                kwargs["preview_chars"] = preview_chars
            if "include_archived" in sig.parameters:
                kwargs["include_archived"] = True
            if "include_subagents" in sig.parameters:
                kwargs["include_subagents"] = True
            if strict and "strict_state" in sig.parameters:
                kwargs["strict_state"] = True
            found.extend(provider.discover(**kwargs))
        except (RuntimeError, sqlite3.Error) as exc:
            if strict:
                raise _CLI_ERROR(
                    f"cannot safely resolve short prefix because {name} store is unreadable ({exc}); "
                    "pass a full UUID or specify --agent"
                ) from exc
    return found


def resolve_session_ref(
    raw: str,
    *,
    agent: Optional[str] = None,
    allow_claude_subagent: bool = False,
    pool: Optional[List[SessionInfo]] = None,
    min_prefix_len: int = 4,
    action: str = "lookup",
) -> Tuple[str, Optional[str]]:
    """解析完整 UUID、codex:// deeplink，或唯一短前缀（类似 git short SHA）。

    返回 (session_id, agent_hint_or_None)。
    完整 UUID 不触发额外 discover，保留现有快路径与精确报错语义。
    """
    sid, hint = normalize_session_id(raw)
    if hint and agent and hint != agent:
        raise _CLI_ERROR(f"{raw} is a {hint} deeplink but --agent {agent} was given")
    if is_uuid(sid):
        return sid, hint or agent

    is_prefix = bool(_SHORT_HEX_RE.match(sid))
    is_claude_sub = allow_claude_subagent and bool(_CLAUDE_SUBAGENT_RE.match(sid))
    if not is_prefix and not is_claude_sub:
        raise _CLI_ERROR(
            f"invalid session id: {raw} (expect UUID, unique prefix, or codex://threads/<uuid>)"
        )
    if is_prefix and len(sid) < min_prefix_len:
        raise _CLI_ERROR(
            f"short prefix {raw!r} is too short for {action} "
            f"(require at least {min_prefix_len} characters or a full UUID)"
        )

    candidates = [agent] if agent else list(AGENT_ORDER)
    sessions = pool if pool is not None else _discover_for_prefix(candidates, strict=True)
    needle = sid.lower()
    matches: dict[Tuple[str, str], str] = {}
    for info in sessions:
        if info.agent not in candidates:
            continue
        if is_claude_sub:
            if info.session_id == sid:
                matches[(info.agent, info.session_id)] = info.session_id
        elif info.session_id.lower().startswith(needle):
            matches[(info.agent, info.session_id)] = info.session_id
        for prior in info.prior_session_ids:
            if prior.lower().startswith(needle):
                matches[(info.agent, prior)] = prior

    if not matches:
        raise _CLI_ERROR(
            f"no session matching prefix {raw!r}; pass a full UUID or run `devflow-cli session list`"
        )
    if len(matches) > 1:
        options = ", ".join(f"{ag}:{mid[:12]}" for ag, mid in sorted(matches)[:6])
        more = f" (+{len(matches) - 6} more)" if len(matches) > 6 else ""
        raise _CLI_ERROR(
            f"ambiguous session prefix {raw!r} ({options}{more}); give more characters or pass --agent"
        )
    matched_agent, matched_id = next(iter(matches))
    return matched_id, matched_agent


def _project_sessions(sessions, selectors, require_match):
    """按一个或多个项目筛选，结果取并集。

    每个值单独匹配（项目名或完整根路径，精确），按值报错；命中的是项目根目录
    集合，所以名字和路径指向同一项目时自然去重，每个会话至多选中一次。
    """
    roots = {cwd: project_root(cwd) for cwd in {session.cwd for session in sessions}}
    projects = {root for root in roots.values() if root is not None}
    selected = set()
    for selector in _filter_values(selectors):
        if not selector.strip():
            raise _CLI_ERROR("--project requires a project name or full root path")
        path = Path(selector).expanduser() if selector == "~" or selector.startswith("~/") else Path(selector)
        if path.is_absolute():
            matches = projects.intersection({path})
        else:
            matches = {root for root in projects if root.name == selector}
        if not matches and require_match:
            raise _CLI_ERROR(f"no matching project: {selector!r}")
        if len(matches) > 1:
            paths = ", ".join(str(root) for root in sorted(matches))
            raise _CLI_ERROR(f"ambiguous project {selector!r}; use a full project path: {paths}")
        selected |= matches
    return [info for info in sessions if roots[info.cwd] in selected]


def _matches_query(info: SessionInfo, needle: str) -> bool:
    fields = (info.title, info.desktop_title, info.head, info.tail, info.cwd, info.session_id)
    return any(needle in (value or "").lower() for value in fields)


def _filter_sessions(
    sessions,
    *,
    since=None,
    older_than=None,
    query=None,
    project=None,
    visibility=None,
    profile=None,
    model_provider=None,
    limit=None,
    show_profiles=False,
    require_project_match=False,
):
    if project is not None:
        sessions = _project_sessions(sessions, project, require_project_match)
    if since is not None:
        cutoff = _parse_since(since, "--since")
        sessions = [s for s in sessions if (s.updated_at or 0) >= cutoff]
    if older_than is not None:
        cutoff = _parse_since(older_than, "--older-than")
        sessions = [s for s in sessions if s.updated_at is not None and s.updated_at < cutoff]
    if query is not None:
        needle = query.strip().lower()
        if not needle:
            raise _CLI_ERROR("--query requires a non-empty keyword")
        sessions = [s for s in sessions if _matches_query(s, needle)]
    if visibility:
        normalized_vis = VISIBILITY_ALIASES.get(visibility, visibility)
        sessions = [s for s in sessions if s.visibility == normalized_vis]
    if model_provider is not None:
        sessions = [s for s in sessions if s.model_provider == model_provider]
    if profile is not None or show_profiles:
        codex_provider.resolve_list_profiles([info for info in sessions if info.agent == "codex" and not info.profile])
    if profile is not None:
        sessions = [info for info in sessions if info.display_profile()[0] == profile]
    if limit is not None:
        if limit <= 0:
            raise _CLI_ERROR(f"--limit must be a positive integer, got {limit}")
        if not any(s.is_subagent for s in sessions):
            by_agent = {}
            for info in sorted(sessions, key=lambda s: (-(s.updated_at or 0), s.session_id)):
                by_agent.setdefault(info.agent, [])
                if len(by_agent[info.agent]) < limit:
                    by_agent[info.agent].append(info)
            sessions = [info for group in by_agent.values() for info in group]
        else:
            present = {(s.agent, s.session_id): s for s in sessions}

            def _root_key(info):
                cur = info
                seen = {(cur.agent, cur.session_id)}
                while cur.is_subagent and cur.parent_id and (cur.agent, cur.parent_id) in present:
                    nxt_key = (cur.agent, cur.parent_id)
                    if nxt_key in seen:
                        return min(seen)
                    seen.add(nxt_key)
                    cur = present[nxt_key]
                return cur.agent, cur.session_id

            by_agent = {}
            kept_roots = set()
            for info in sorted(sessions, key=lambda s: (-(s.updated_at or 0), s.session_id)):
                key = (info.agent, info.session_id)
                if _root_key(info) != key or key in kept_roots:
                    continue
                by_agent.setdefault(info.agent, [])
                if len(by_agent[info.agent]) < limit:
                    by_agent[info.agent].append(info)
                    kept_roots.add(key)
            sessions = [info for info in sessions if _root_key(info) in kept_roots]
    return sessions


def _undefined_codex_providers(sessions: List[SessionInfo]) -> set:
    codex_providers = {s.model_provider for s in sessions if s.agent == "codex" and s.model_provider}
    if not codex_providers:
        return set()
    try:
        known = set(codex_provider.known_providers().keys())
    except Exception:  # noqa: BLE001 — 只读列表不应因配置文件异常失败
        return set()
    return codex_providers - known


def _cli_executable() -> str:
    argv0 = sys.argv[0] if sys.argv else ""
    if not argv0 or Path(argv0).name != "devflow-cli":
        return "devflow-cli"
    # 通过 PATH 调用（绝对路径指向已安装的 devflow-cli）时显示简洁命令名；
    # 在开发仓以相对路径（如 ./bin/devflow-cli）调用时保留原样，方便直接复制执行。
    if not Path(argv0).is_absolute():
        return argv0
    on_path = shutil.which("devflow-cli")
    if on_path:
        try:
            if Path(on_path).resolve() == Path(argv0).resolve():
                return "devflow-cli"
        except OSError:
            pass
    return argv0


def _hint_short_id(info: SessionInfo, pool: List[SessionInfo]) -> str:
    """为提示命令生成无冲突短前缀（UUID 默认 8 位，冲突时扩到第二段 13 位或全量）。"""
    sid = info.session_id
    if not is_uuid(sid):
        return sid
    other_ids = [s.session_id.lower() for s in pool if s.session_id != sid]
    for length in (8, 13):
        prefix = sid[:length].lower()
        if not any(oid.startswith(prefix) for oid in other_ids):
            return sid[:length]
    return sid


def _top_project_selector(
    sessions: List[SessionInfo],
    pool: List[SessionInfo],
) -> Optional[Tuple[str, int]]:
    """找出当前列表中最占空间的真实项目，返回 (无歧义 --project 参数, 总字节数)。

    仅当当前结果覆盖至少 2 个不同真实项目时返回，避免重复筛选单一项目。
    """
    home = Path.home()
    by_root: dict[Path, int] = {}
    for info in sessions:
        root = project_root(info.cwd)
        if root is None or is_virtual_project(root, home):
            continue
        by_root[root] = by_root.get(root, 0) + (info.size_bytes or 0)
    if len(by_root) < 2:
        return None
    top_root, top_bytes = max(by_root.items(), key=lambda kv: (kv[1], kv[0].name))

    # 检查项目名在全量会话中是否重名；重名时改用 ~/... 路径避免 --project 报 ambiguous
    all_roots = {
        r for r in (project_root(s.cwd) for s in pool)
        if r is not None and not is_virtual_project(r, home)
    }
    same_name = [r for r in all_roots if r.name == top_root.name]
    if len(same_name) <= 1 and top_root.name:
        selector = top_root.name
    else:
        try:
            selector = str(Path("~") / top_root.relative_to(home)) if top_root.is_relative_to(home) else str(top_root)
        except ValueError:
            selector = str(top_root)
    return selector, top_bytes


def _codex_migration_hint(
    sessions: List[SessionInfo],
    *,
    filters: dict,
    undefined_providers: set,
    exe: str,
) -> Optional[Tuple[str, str]]:
    """为 Codex 会话生成一条可直接执行的 profile / provider 迁移命令 (label, cmd)。"""
    codex_mains = [
        s for s in sessions
        if s.agent == "codex" and not s.is_subagent and not s.archived
        and s.model_provider and s.model_provider not in undefined_providers
    ]
    if not codex_mains:
        return None
    counts: dict[Tuple[str, str], int] = {}
    for info in codex_mains:
        key = (info.display_profile()[0], info.model_provider)
        counts[key] = counts.get(key, 0) + 1
    (src_profile, src_provider), _ = max(counts.items(), key=lambda kv: (kv[1], kv[0]))

    default_provider = (
        codex_provider.DEFAULT_PROVIDER
        if isinstance(getattr(codex_provider, "DEFAULT_PROVIDER", None), str)
        else "openai"
    )
    target = codex_provider.suggest_provider(src_provider)
    target_profile: Optional[str] = None
    try:
        sources = codex_provider.known_providers()
    except Exception:  # noqa: BLE001 — 只读列表不应因配置文件异常失败
        sources = {}
    if not target or target == src_provider:
        # 找不到单一默认迁移目标时，从其它已定义自定义服务商中选一个，或回落到默认 openai
        customs = sorted(
            name for name, where in sources.items()
            if name != src_provider and "builtin" not in where
        )
        if customs:
            target = customs[0]
        elif src_provider != default_provider:
            target = default_provider
        else:
            return None
    where = sources.get(target, [])
    if where and "builtin" not in where and "config" not in where and len(where) > 1:
        target_profile = where[0]

    replay = {k: v for k, v in filters.items() if k != "limit"}
    if src_profile != NO_PROFILE:
        replay["profile"] = src_profile
        src_label = src_profile
    else:
        replay["model_provider"] = src_provider
        src_label = src_provider
    mig = [*_filter_flags(replay, "set-provider"), "--provider", target]
    if target_profile:
        mig.extend(["--provider-profile", target_profile])
    dst_label = target_profile or target
    return f"迁移 {src_label} → {dst_label}", shlex.join([exe, "session", "set-provider", *mig])


def _build_list_hints(
    sessions: List[SessionInfo],
    *,
    selected: List[str],
    explicit_agent: bool,
    filters: dict,
    orphans: tuple,
    undefined_providers: set,
    include_subagents: bool,
    group_by: str = "project",
    sort_by: str = "time",
    verbose: bool = False,
    id_pool: Optional[List[SessionInfo]] = None,
) -> List[SessionHint]:
    """根据当前查询与列表信号，预测最常用的可复制快捷命令（不硬推全量删除）。"""
    exe = _cli_executable()
    agent_flags = [part for name in selected for part in ("--agent", name)] if explicit_agent else []
    prefix_pool = id_pool if id_pool is not None else sessions
    seen_cmds: set[str] = set()

    def _add(bucket: List[SessionHint], kind: str, summary: str, cmd: str) -> None:
        if cmd and cmd not in seen_cmds:
            seen_cmds.add(cmd)
            bucket.append(SessionHint(kind=kind, summary=summary, command=cmd))

    diagnostics: List[SessionHint] = []
    must_actions: List[SessionHint] = []
    actions: List[SessionHint] = []
    tips: List[SessionHint] = []

    # 1. 异常与安全回收信号（始终置顶）
    desktop_deleted = [s for s in sessions if s.agent == "claude" and s.visibility == "desktop-deleted"]
    if desktop_deleted:
        dd_size = format_size(sum(s.size_bytes or 0 for s in desktop_deleted))
        meta = f"{len(desktop_deleted)}条 · {dd_size}" if dd_size else f"{len(desktop_deleted)}条"
        _add(
            diagnostics,
            "diagnostic",
            f"清理幽灵会话 ({meta})",
            shlex.join([exe, "session", "purge", "--desktop-deleted", "--dry-run"]),
        )

    if orphans and orphans[0]:
        sz = format_size(orphans[1]) if orphans[1] else ""
        meta = f"{orphans[0]}项 · {sz}" if sz else f"{orphans[0]}项"
        _add(
            diagnostics,
            "diagnostic",
            f"回收无主残留 ({meta})",
            shlex.join([exe, "session", "gc", *agent_flags, "--dry-run"]),
        )

    for bad in sorted(undefined_providers)[:2]:
        affected = [s for s in sessions if s.agent == "codex" and s.model_provider == bad and not s.is_subagent]
        if not affected:
            continue
        target = codex_provider.suggest_provider(bad) or codex_provider.DEFAULT_PROVIDER
        _add(
            diagnostics,
            "diagnostic",
            f"修复未定义服务商 ({len(affected)}条)",
            shlex.join([exe, "session", "set-provider", "--from-provider", bad, "--provider", target]),
        )

    # 2. 空结果态：按当前条件逐步放宽筛选
    if not sessions:
        if explicit_agent and filters:
            broad_flags = _filter_flags(filters, "list")
            if broad_flags:
                _add(tips, "tip", "跨客户端重搜", shlex.join([exe, "session", "list", *broad_flags]))
        if "since" in filters or "older_than" in filters:
            no_time = {k: v for k, v in filters.items() if k not in ("since", "older_than")}
            if no_time or explicit_agent:
                _add(
                    tips,
                    "tip",
                    "去掉时间范围",
                    shlex.join([exe, "session", "list", *agent_flags, *_filter_flags(no_time, "list")]),
                )
        if "visibility" in filters:
            no_vis = {k: v for k, v in filters.items() if k != "visibility"}
            if no_vis or explicit_agent:
                _add(
                    tips,
                    "tip",
                    "不限可见端",
                    shlex.join([exe, "session", "list", *agent_flags, *_filter_flags(no_vis, "list")]),
                )
        if filters or explicit_agent:
            _add(tips, "tip", "查看全部会话", shlex.join([exe, "session", "list"]))
        return (diagnostics[:3] + tips)[:6]

    # 3. 公共上下文信号
    narrowed = any(name not in ("since", "limit") for name in filters)
    primary = [s for s in sessions if not s.is_subagent] if include_subagents else list(sessions)
    agents_in_view = sorted({s.agent for s in sessions})
    folded_subagents = sum(s.subagent_count for s in sessions) if not include_subagents else 0
    current_list_flags = agent_flags + _filter_flags(filters, "list")
    sort_flags = ["--sort", sort_by] if sort_by != "time" else []
    group_flags = ["--group-by", group_by] if group_by != "project" else []
    view_flags = group_flags + sort_flags
    no_limit_flags = agent_flags + _filter_flags({k: v for k, v in filters.items() if k != "limit"}, "list")

    dominant_agent: Optional[Tuple[str, int]] = None
    if not explicit_agent and len(agents_in_view) >= 2:
        counts = [(ag, sum(1 for s in primary if s.agent == ag)) for ag in agents_in_view]
        dominant_agent = max(counts, key=lambda kv: (kv[1], kv[0]))

    cli_only_count = sum(1 for s in primary if s.visibility == "local-only")
    has_cli_split = (
        "visibility" not in filters
        and cli_only_count > 0
        and cli_only_count < len(primary)
    )

    if narrowed:
        # 筛选收窄态：命中唯一会话时直接给查看/恢复；多条命中时不猜单条 ID，给细化筛选与安全预览清理
        if len(primary) == 1:
            only = primary[0]
            sid = _hint_short_id(only, prefix_pool)
            _add(actions, "action", "查看会话详情", shlex.join([exe, "session", "show", sid]))
            if _can_resume(only)[0]:
                _add(actions, "action", "恢复该会话", shlex.join([exe, "session", "resume", sid]))
            if not verbose:
                _add(tips, "tip", "查看首尾预览", shlex.join([exe, "session", "list", *current_list_flags, "--verbose"]))
        else:
            if folded_subagents > 0:
                _add(
                    tips,
                    "tip",
                    f"展开子会话 ({folded_subagents})",
                    shlex.join([exe, "session", "list", *current_list_flags, *view_flags, "--include-subagents"]),
                )
            if not verbose and len(primary) <= 15:
                _add(tips, "tip", "查看首尾预览", shlex.join([exe, "session", "list", *current_list_flags, "--verbose"]))
            if dominant_agent is not None:
                dom_ag, dom_cnt = dominant_agent
                _add(
                    tips,
                    "tip",
                    f"只看 {dom_ag} ({dom_cnt}条)",
                    shlex.join([exe, "session", "list", *current_list_flags, "--agent", dom_ag]),
                )
            if has_cli_split:
                _add(
                    tips,
                    "tip",
                    f"仅看 CLI 会话 ({cli_only_count}条)",
                    shlex.join([exe, "session", "list", *current_list_flags, "--visibility", "cli"]),
                )
            if "query" not in filters:
                _add(
                    tips,
                    "tip",
                    "关键词搜索",
                    f"{shlex.join([exe, 'session', 'list', *no_limit_flags, '-q'])} <关键词>",
                )

        purge_flags = _filter_flags(filters, "purge")
        purge_targets = [s for s in primary if not s.archived]
        purge_agents = sorted({s.agent for s in purge_targets})
        for agent in purge_agents:
            ag_sessions = [s for s in purge_targets if s.agent == agent]
            cnt = len(ag_sessions)
            ag_sz = format_size(sum(s.size_bytes or 0 for s in ag_sessions))
            label = (
                f"预览清理 {agent} ({ag_sz})"
                if len(primary) == 1 and ag_sz
                else f"预览清理 {agent} ({cnt}条)"
            )
            _add(
                must_actions,
                "action",
                label,
                shlex.join([exe, "session", "purge", "--agent", agent, *purge_flags, "--dry-run"]),
            )

        if "older_than" in filters:
            age = filters["older_than"]
            _add(
                tips,
                "tip",
                f"回收 {age} 缓存 (预览)",
                shlex.join([exe, "session", "gc", *agent_flags, "--older-than", age, "--dry-run"]),
            )

        if "profile" in filters or "model_provider" in filters or agents_in_view == ["codex"]:
            mig_hint = _codex_migration_hint(
                sessions, filters=filters, undefined_providers=undefined_providers, exe=exe
            )
            if mig_hint is not None:
                _add(must_actions, "action", mig_hint[0], mig_hint[1])

        kept_diags = diagnostics[:3]
        # 窄筛选下优先保证所有匹配的 purge / set-provider 动作完整展示，其余位置填细化命令
        budget = max(7, len(kept_diags) + len(must_actions) + 2)
        rem = max(0, budget - len(kept_diags) - len(must_actions))
        extra = (actions + tips)[:rem]
        return kept_diags + extra + must_actions

    # 4. 全量 / 宽泛浏览态：结合当前结果提供高频筛选、分组、子会话展开与检索命令（绝不推批量删除，也不乱猜单条 ID）
    now = time.time()
    if "since" not in filters and "older_than" not in filters:
        stale_cutoff = now - _STALE_DAYS * 86400
        stale = [s for s in sessions if s.updated_at is not None and s.updated_at < stale_cutoff]
        stale_bytes = sum(s.size_bytes or 0 for s in stale)
        if len(stale) >= 3 or (stale and stale_bytes >= 10 * 1024 * 1024):
            _add(
                tips,
                "tip",
                f"{_STALE_DAYS}天前旧会话 ({len(stale)}条)",
                shlex.join([exe, "session", "list", *agent_flags, "--older-than", f"{_STALE_DAYS}d"]),
            )
    elif "since" in filters:
        _add(tips, "tip", "查看全部历史", shlex.join([exe, "session", "list", *agent_flags]))

    if "project" not in filters:
        top_proj = _top_project_selector(sessions, prefix_pool)
        if top_proj is not None:
            proj_sel, proj_bytes = top_proj
            proj_sz = f" ({format_size(proj_bytes)})" if proj_bytes else ""
            _add(
                tips,
                "tip",
                f"聚焦最大项目{proj_sz}",
                shlex.join([exe, "session", "list", *no_limit_flags, "--project", proj_sel, *sort_flags]),
            )

    if len(agents_in_view) > 1 and group_by != "agent":
        _add(
            tips,
            "tip",
            "按客户端分组",
            shlex.join([exe, "session", "list", *current_list_flags, "--group-by", "agent", *sort_flags]),
        )
    elif group_by == "agent":
        _add(
            tips,
            "tip",
            "按项目分组",
            shlex.join([exe, "session", "list", *current_list_flags, "--group-by", "project", *sort_flags]),
        )

    if dominant_agent is not None:
        dom_ag, dom_cnt = dominant_agent
        _add(
            tips,
            "tip",
            f"只看 {dom_ag} ({dom_cnt}条)",
            shlex.join([exe, "session", "list", *no_limit_flags, "--agent", dom_ag, *sort_flags]),
        )

    if has_cli_split:
        _add(
            tips,
            "tip",
            f"仅看 CLI 会话 ({cli_only_count}条)",
            shlex.join([exe, "session", "list", *no_limit_flags, "--visibility", "cli", *sort_flags]),
        )

    if folded_subagents > 0 and not include_subagents:
        _add(
            tips,
            "tip",
            f"展开子会话 ({folded_subagents})",
            shlex.join([exe, "session", "list", *current_list_flags, *view_flags, "--include-subagents"]),
        )

    if len(primary) >= 2 and "query" not in filters:
        _add(
            tips,
            "tip",
            "关键词搜索",
            f"{shlex.join([exe, 'session', 'list', *no_limit_flags, '-q'])} <关键词>",
        )

    if not verbose and len(primary) <= 15:
        _add(
            tips,
            "tip",
            "查看首尾预览",
            shlex.join([exe, "session", "list", *current_list_flags, "--verbose"]),
        )

    if agents_in_view == ["codex"] or selected == ["codex"]:
        mig_hint = _codex_migration_hint(
            sessions, filters=filters, undefined_providers=undefined_providers, exe=exe
        )
        if mig_hint is not None:
            _add(must_actions, "action", mig_hint[0], mig_hint[1])

    if len(primary) == 1:
        only = primary[0]
        sid = _hint_short_id(only, prefix_pool)
        _add(actions, "action", "查看会话详情", shlex.join([exe, "session", "show", sid]))
        if _can_resume(only)[0]:
            _add(actions, "action", "恢复该会话", shlex.join([exe, "session", "resume", sid]))
        _add(
            must_actions,
            "action",
            "预览删除该会话",
            shlex.join([exe, "session", "purge", "--dry-run", sid]),
        )
    else:
        _add(
            must_actions,
            "action",
            "预览删除指定会话",
            f"{shlex.join([exe, 'session', 'purge', '--dry-run'])} <ID>",
        )

    _add(
        tips,
        "tip",
        "回收过期缓存 (预览)",
        shlex.join([exe, "session", "gc", *agent_flags, "--older-than", f"{_STALE_DAYS}d", "--dry-run"]),
    )

    kept_diags = diagnostics[:3]
    budget = 7
    rem = max(0, budget - len(kept_diags) - len(must_actions))
    return kept_diags + (actions + tips)[:rem] + must_actions


def command_session_list(args) -> None:
    _validate_preview_chars(args.preview_chars)
    selected = _selected_agents(args)
    include_subagents = bool(getattr(args, "include_subagents", False))
    group_by = getattr(args, "group_by", "project")
    sort_by = getattr(args, "sort", "time")
    all_sessions = []
    for name in selected:
        all_sessions.extend(
            PROVIDERS[name].discover(
                preview_chars=args.preview_chars,
                include_subagents=include_subagents,
            )
        )
    filters = _session_filters(args)
    try:
        sessions = _filter_sessions(list(all_sessions), show_profiles=True, **filters)
    except RuntimeError as exc:
        raise _CLI_ERROR(str(exc)) from exc
    if args.json:
        print(render_json(sessions))
        return
    # 页脚顺带报一次 A 档无主数：list 是唯一每天都跑的只读命令，把它当成 gc 的常驻探测器
    orphans = gc_domain.orphan_summary([n for n in selected if n in gc_domain.AGENT_ORDER])
    undefined = _undefined_codex_providers(sessions)
    agent_flags = [part for name in selected for part in ("--agent", name)] if args.agent else []
    extra_list_flags = []
    if include_subagents:
        extra_list_flags.append("--include-subagents")
    if group_by != "project":
        extra_list_flags.extend(["--group-by", group_by])
    if sort_by != "time":
        extra_list_flags.extend(["--sort", sort_by])
    hints = _build_list_hints(
        sessions,
        selected=selected,
        explicit_agent=bool(args.agent),
        filters=filters,
        orphans=orphans,
        undefined_providers=undefined,
        include_subagents=include_subagents,
        group_by=group_by,
        sort_by=sort_by,
        verbose=args.verbose,
        id_pool=all_sessions,
    )
    print(render_text(
        sessions,
        orphans=orphans,
        verbose=args.verbose,
        list_flags=agent_flags + _filter_flags(filters, "list") + extra_list_flags,
        include_subagents=include_subagents,
        group_by=group_by,
        sort_by=sort_by,
        hints=hints,
        undefined_providers=undefined,
    ))


def _can_resume(info: SessionInfo) -> Tuple[bool, str]:
    """`session show` 与 `session resume` 共用的可恢复判定。"""
    if info.is_subagent and info.agent == "claude":
        parent = info.parent_id or "(unknown)"
        return False, f"{info.session_id} is a Claude subagent; resume its parent session {parent} instead"
    return True, ""


def _resume_argv(info: SessionInfo) -> Tuple[List[str], Optional[Path], str]:
    """构建各客户端原生恢复命令、工作目录，以及可选提示。

    Codex 仅在会话明确记录了 profile（或运行中进程带了 --profile）时传递 `--profile`；
    仅靠 provider 推断出的 profile 不直接注入命令，避免拿猜错的配置启动，而是通过提示告知。
    """
    cwd = Path(info.cwd) if info.cwd and Path(info.cwd).is_dir() else None
    if info.agent == "claude":
        return ["claude", "--resume", info.session_id], cwd, ""
    if info.agent == "codex":
        confirmed = info.profile or info.running_profile
        if confirmed:
            return ["codex", "--profile", confirmed, "resume", info.session_id], cwd, ""
        hint = ""
        if info.inferred_profile:
            hint = (
                f"未记录 profile（按服务商推断可能是 {info.inferred_profile}）；"
                f"如需显式指定可运行：codex --profile {info.inferred_profile} resume {info.session_id}"
            )
        return ["codex", "resume", info.session_id], cwd, hint
    if info.agent == "antigravity":
        return ["agy", "--resume", info.session_id], cwd, ""
    raise _CLI_ERROR(f"resume is not supported for agent {info.agent}")


def _load_session_detail(raw_id: str, *, agent: Optional[str], preview_chars: int) -> Tuple[SessionInfo, List[SessionInfo]]:
    candidates = [agent] if agent else list(AGENT_ORDER)
    pool = _discover_for_prefix(candidates, preview_chars=preview_chars, strict=True)
    sid, matched_agent = resolve_session_ref(
        raw_id, agent=agent, allow_claude_subagent=True, pool=pool, min_prefix_len=4, action="show/resume"
    )
    target_agent = matched_agent or agent
    matches = [
        s for s in pool
        if s.session_id == sid and (not target_agent or s.agent == target_agent)
    ]
    if not matches:
        # 可能是历史快照 ID
        for s in pool:
            if sid in s.prior_session_ids and (not target_agent or s.agent == target_agent):
                raise _CLI_ERROR(
                    f"{sid} is a Claude rewind history snapshot of {s.session_id}; "
                    f"inspect the active session instead: devflow-cli session show {s.session_id}"
                )
        raise _CLI_ERROR(f"session {raw_id} not found")
    if len(matches) > 1 and len({m.agent for m in matches}) > 1:
        agents_str = "/".join(sorted({m.agent for m in matches}))
        raise _CLI_ERROR(f"session {sid} matches multiple agents ({agents_str}); pass --agent")
    info = sorted(matches, key=lambda s: -(s.updated_at or 0))[0]
    if info.agent == "codex":
        codex_provider.resolve_list_profiles([info])
    return info, pool


def command_session_show(args) -> None:
    _validate_preview_chars(args.preview_chars)
    info, pool = _load_session_detail(args.id, agent=args.agent, preview_chars=args.preview_chars)
    by_key = {(s.agent, s.session_id): s for s in pool}
    children = [
        by_key[(info.agent, cid)]
        for cid in info.subagent_ids
        if (info.agent, cid) in by_key
    ]
    parent = by_key.get((info.agent, info.parent_id)) if info.parent_id else None
    provider_defined: Optional[bool] = None
    if info.agent == "codex" and info.model_provider:
        try:
            provider_defined = info.model_provider in codex_provider.known_providers()
        except Exception:  # noqa: BLE001
            provider_defined = None

    exe = _cli_executable()
    resume_cmd = ""
    resume_hint = ""
    resumable, _ = _can_resume(info)
    if resumable:
        argv, _, resume_hint = _resume_argv(info)
        resume_cmd = shlex.join(argv)
    purge_cmd = shlex.join([exe, "session", "purge", "--dry-run", info.session_id])
    set_provider_cmd = ""
    if info.agent == "codex" and provider_defined is False and info.model_provider:
        target = codex_provider.suggest_provider(info.model_provider) or (
            codex_provider.DEFAULT_PROVIDER
            if isinstance(getattr(codex_provider, "DEFAULT_PROVIDER", None), str)
            else "openai"
        )
        set_provider_cmd = shlex.join([exe, "session", "set-provider", info.session_id, "--provider", target])

    if args.json:
        payload = session_to_dict(info)
        payload["provider_defined"] = provider_defined
        payload["resume_command"] = resume_cmd or None
        payload["resume_hint"] = resume_hint or None
        payload["purge_dry_run_command"] = purge_cmd
        payload["set_provider_command"] = set_provider_cmd or None
        payload["children"] = [session_to_dict(c) for c in children]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    print(render_session_detail(
        info,
        children=children,
        parent=parent,
        resume_command=resume_cmd,
        resume_hint=resume_hint,
        purge_command=purge_cmd,
        set_provider_command=set_provider_cmd,
        provider_defined=provider_defined,
    ))


def command_session_resume(args) -> None:
    if getattr(args, "json", False) and not args.dry_run:
        raise _CLI_ERROR("--json on `session resume` requires --dry-run")
    info, _ = _load_session_detail(args.id, agent=args.agent, preview_chars=0)
    resumable, reason = _can_resume(info)
    if not resumable:
        raise _CLI_ERROR(reason)
    argv, cwd, hint = _resume_argv(info)
    if args.dry_run:
        if getattr(args, "json", False):
            cmd_text = (
                f"cd {shlex.quote(str(cwd))} && {shlex.join(argv)}" if cwd else shlex.join(argv)
            )
            print(json.dumps({
                "dry_run": True,
                "agent": info.agent,
                "product": product_label(info),
                "session_id": info.session_id,
                "cwd": str(cwd) if cwd else None,
                "argv": argv,
                "command": cmd_text,
                "hint": hint or None,
            }, ensure_ascii=False, indent=2))
            return
        if hint:
            print(f"note: {hint}")
        if cwd:
            print(f"[dry-run] cd {shlex.quote(str(cwd))} && {shlex.join(argv)}")
        else:
            print(f"[dry-run] {shlex.join(argv)}")
        return
    if hint:
        print(f"note: {hint}")
    binary = shutil.which(argv[0])
    if binary is None:
        raise _CLI_ERROR(f"PATH 里未找到 {argv[0]}，无法恢复该 {info.agent} 会话")
    completed = subprocess.run(argv, cwd=str(cwd) if cwd else None)
    if completed.returncode:
        raise SystemExit(completed.returncode)


def _bulk_session_ids(args, filters) -> list:
    """按 Agent 和筛选条件枚举目标，--all 包含归档，--keep 豁免指定 ID。"""
    if args.ids:
        raise _CLI_ERROR("--all and explicit session ids are mutually exclusive")
    if not args.agent:
        raise _CLI_ERROR(
            f"--all requires --agent {'|'.join(AGENT_ORDER)} "
            "(refuses to wipe every agent in one command)"
        )
    try:
        discover_kwargs = {"include_archived": args.all}
        if getattr(args, "preview_chars", None) is not None and "query" in filters:
            discover_kwargs["preview_chars"] = args.preview_chars
        # Codex 的归档属性只在 state_5.sqlite 的 threads 真相源里可靠。
        if args.agent == "codex":
            sessions = PROVIDERS[args.agent].discover(
                strict_state=True,
                strict_catalog="visibility" in filters,
                **discover_kwargs,
            )
        elif "visibility" in filters:
            sessions = PROVIDERS[args.agent].discover(strict_catalog=True, **discover_kwargs)
        else:
            sessions = PROVIDERS[args.agent].discover(**discover_kwargs)
    except sqlite3.Error as exc:
        raise _sqlite_error(exc) from exc
    except RuntimeError as exc:
        raise _CLI_ERROR(str(exc)) from exc

    keep = []
    for raw in args.keep:
        sid, hint = normalize_session_id(raw)
        if not _candidate_agents(sid):
            # 允许短前缀 --keep，需至少 8 位并在当前 agent 的会话池里解析
            if _SHORT_HEX_RE.match(sid):
                sid, hint = resolve_session_ref(
                    raw, agent=args.agent, pool=sessions,
                    min_prefix_len=_DESTRUCTIVE_MIN_PREFIX, action="--keep",
                )
            else:
                raise _CLI_ERROR(
                    f"invalid --keep id: {raw} (expect UUID, >=8-char unique prefix, or codex://threads/<uuid>)"
                )
        if hint and hint != args.agent:
            raise _CLI_ERROR(f"--keep {raw} is a {hint} deeplink but --agent {args.agent} was given")
        if sid not in keep:
            keep.append(sid)

    found = {info.session_id for info in sessions}
    subagent_owner = {
        sub: info.session_id for info in sessions for sub in info.subagent_ids
    }
    prior_owner = {
        prior: info.session_id for info in sessions for prior in info.prior_session_ids
    }
    for sid in keep:
        if sid not in found and sid in subagent_owner:
            owner = subagent_owner[sid]
            raise _CLI_ERROR(
                f"--keep id {sid} is a subagent of {owner}; keep the main session {owner} instead"
            )
        if sid not in found and sid in prior_owner:
            owner = prior_owner[sid]
            raise _CLI_ERROR(
                f"--keep id {sid} is a rewind history snapshot of {owner}; keep the main session {owner} instead"
            )
    missing = [sid for sid in keep if sid not in found]
    if missing:
        raise _CLI_ERROR(
            f"--keep id(s) not found among {args.agent} sessions: {', '.join(missing)}"
        )
    condition = ""
    limit = {name: value for name, value in filters.items() if name == "limit"}
    matching = {name: value for name, value in filters.items() if name != "limit"}
    whole, partly = whole_sessions(
        sessions, _filter_sessions(sessions, require_project_match=True, **matching)
    )
    if not getattr(args, "json", False):
        _note_partly_selected(partly, "does not match the filters")
    sessions = _filter_sessions(whole, **limit)
    for name, value in filters.items():
        for item in _filter_values(value):
            condition += f"; {name.replace('_', '-')}={item}"
    targets = [info.session_id for info in sessions if info.session_id not in keep]
    if not getattr(args, "json", False):
        print(
            f"targets: {len(targets)} of {len(found)} {args.agent} session(s) "
            f"({len(keep)} kept via --keep{condition})"
        )
    return targets


def _note_partly_selected(partly, reason) -> None:
    """按 id 删除会删掉一个会话的全部转录，只有一部分符合条件的整个保留。"""
    if partly:
        print(f"kept {len(partly)} session(s) that have another transcript which {reason}: {', '.join(partly)}")


def _desktop_deleted_ids(args) -> list:
    """`--desktop-deleted`：Claude Desktop 里删过、转录还在的 session（`list` 里的
    `desktop-deleted`）。只属于 claude，与显式 id / --all 互斥。"""
    if args.agent and args.agent != "claude":
        raise _CLI_ERROR(f"--desktop-deleted only applies to claude, not --agent {args.agent}")
    args.agent = "claude"
    try:
        found = claude_provider.discover(strict_catalog=True)
    except RuntimeError as exc:
        raise _CLI_ERROR(str(exc))
    whole, partly = claude_provider.desktop_deleted(found)
    if not getattr(args, "json", False):
        _note_partly_selected(partly, "is not deleted in Claude Desktop")
    targets = [info.session_id for info in whole]
    if not getattr(args, "json", False):
        print(
            f"targets: {len(targets)} of {len({info.session_id for info in found})} claude session(s)"
            " (deleted in Claude Desktop, transcript still present)"
        )
    return targets


def _expand_grouped(grouped: dict) -> tuple:
    expanded_by_agent = {}
    total_subagents = 0
    total_priors = 0
    for name, agent_ids in grouped.items():
        selected_set = set(agent_ids)
        expand = getattr(PROVIDERS[name], "expand_purge_ids", None)
        expanded = expand(agent_ids) if inspect.isfunction(expand) else {}
        extra_subs = sorted({sub for subs in expanded.values() for sub in subs} - selected_set)
        expand_prior = getattr(PROVIDERS[name], "expand_prior_ids", None)
        prior_map = expand_prior(agent_ids) if inspect.isfunction(expand_prior) else {}
        extra_priors = sorted({p for ps in prior_map.values() for p in ps} - selected_set)
        expanded_by_agent[name] = (expanded, extra_subs, prior_map, extra_priors)
        total_subagents += len(extra_subs)
        total_priors += len(extra_priors)
    return expanded_by_agent, total_subagents, total_priors


def _extra_suffix(sub_count: int, prior_count: int) -> str:
    parts = []
    if sub_count:
        parts.append(f"{sub_count} subagent(s)")
    if prior_count:
        parts.append(f"{prior_count} history snapshot(s)")
    return f" (+ {', '.join(parts)})" if parts else ""


def _confirm_bulk(count: int, args, extra_subagents: int = 0, extra_priors: int = 0) -> bool:
    """批量删除前确认：终端里问一次；非交互环境必须显式 --yes。"""
    if args.yes:
        return True
    if not sys.stdin.isatty():
        suffix = _extra_suffix(extra_subagents, extra_priors)
        raise _CLI_ERROR(
            f"refusing to purge {count} session(s){suffix} without confirmation; "
            "rerun in a terminal, add --dry-run to preview, or add --yes"
        )
    parts = []
    if extra_subagents:
        parts.append(f"{extra_subagents} 个关联 subagent")
    if extra_priors:
        parts.append(f"{extra_priors} 个历史快照")
    extra_text = f"（含 {'、'.join(parts)}）" if parts else ""
    try:
        answer = input(f"确认永久删除以上 {count} 个会话{extra_text}？不可恢复 [y/N] ")
    except EOFError:
        answer = ""
    return answer.strip().lower() in ("y", "yes")


def command_session_purge(args) -> None:
    if getattr(args, "json", False) and not args.dry_run:
        raise _CLI_ERROR("--json on `session purge` requires --dry-run")
    _validate_preview_chars(args.preview_chars)
    filters = _session_filters(args)
    for name in filters:
        if not args.agent or args.ids or args.desktop_deleted:
            raise _CLI_ERROR(f"{_filter_flag(name, 'purge')} requires --agent without explicit ids or --desktop-deleted")
    if args.keep and (not args.agent or args.ids or args.desktop_deleted):
        raise _CLI_ERROR("--keep only applies to --agent bulk purges (without explicit ids or --desktop-deleted)")
    if args.desktop_deleted and (args.ids or args.all):
        raise _CLI_ERROR("--desktop-deleted cannot be combined with explicit ids or --all")
    bulk = bool(args.all or args.desktop_deleted or (args.agent and not args.ids))
    if args.all or (args.agent and not args.ids and not args.desktop_deleted):
        ids = _bulk_session_ids(args, filters)
        if not ids:
            if getattr(args, "json", False):
                print(json.dumps({
                    "dry_run": True, "targets": [], "total": 0,
                    "extra_subagents": 0, "extra_priors": 0,
                }, ensure_ascii=False, indent=2))
            else:
                print(f"result: OK — no {args.agent} session(s) to purge")
            return
    elif args.desktop_deleted:
        ids = _desktop_deleted_ids(args)
        if not ids:
            if getattr(args, "json", False):
                print(json.dumps({
                    "dry_run": True, "targets": [], "total": 0,
                    "extra_subagents": 0, "extra_priors": 0,
                }, ensure_ascii=False, indent=2))
            else:
                print("result: OK — no desktop-deleted claude session(s) to purge")
            return
    elif args.ids:
        ids = args.ids
    else:
        raise _CLI_ERROR(
            "specify session ids, --agent <name> to purge its listed sessions,"
            " or --desktop-deleted for claude sessions deleted in Claude Desktop"
        )

    normalized = []
    seen = set()
    prefix_pool = None
    used_prefix = False
    for raw in ids:
        sid, hint = normalize_session_id(raw)
        if not _candidate_agents(sid):
            if _SHORT_HEX_RE.match(sid):
                if len(sid) < _DESTRUCTIVE_MIN_PREFIX:
                    raise _CLI_ERROR(
                        f"short prefix {raw!r} is too short for purge "
                        f"(require at least {_DESTRUCTIVE_MIN_PREFIX} characters or a full UUID)"
                    )
                if prefix_pool is None:
                    prefix_pool = _discover_for_prefix(
                        [args.agent] if args.agent else list(AGENT_ORDER), strict=True
                    )
                sid, hint = resolve_session_ref(
                    raw, agent=args.agent, pool=prefix_pool,
                    min_prefix_len=_DESTRUCTIVE_MIN_PREFIX, action="purge",
                )
                used_prefix = True
                if not getattr(args, "json", False):
                    print(f"resolved prefix {raw!r} -> {hint}:{sid}")
            else:
                raise _CLI_ERROR(
                    f"invalid session id: {raw} (expect UUID, >=8-char unique prefix, or codex://threads/<uuid>)"
                )
        if args.agent and hint and args.agent != hint:
            raise _CLI_ERROR(
                f"{raw} is a {hint} deeplink but --agent {args.agent} was given"
            )
        if sid not in seen:
            seen.add(sid)
            normalized.append((sid, hint))

    grouped = {}
    for sid, hint in normalized:
        if args.agent:
            grouped.setdefault(args.agent, []).append(sid)
            continue
        owners = _detect_owner(sid, hint)
        if not owners:
            raise _CLI_ERROR(
                f"session {sid} not found in any agent store; pass --agent to force"
            )
        if len(owners) > 1:
            raise _CLI_ERROR(f"session {sid} matches multiple agents; pass --agent")
        grouped.setdefault(owners[0], []).append(sid)

    total = sum(len(agent_ids) for agent_ids in grouped.values())
    if args.dry_run:
        expanded_by_agent, total_subagents, total_priors = _expand_grouped(grouped)
        if getattr(args, "json", False):
            entries = []
            for name, agent_ids in grouped.items():
                expanded, _, prior_map, _ = expanded_by_agent[name]
                selected_set = set(agent_ids)
                for sid in agent_ids:
                    entries.append({
                        "agent": name,
                        "session_id": sid,
                        "subagents": [sub for sub in expanded.get(sid, ()) if sub not in selected_set],
                        "prior_sessions": [p for p in prior_map.get(sid, ()) if p not in selected_set],
                    })
            print(json.dumps({
                "dry_run": True,
                "targets": entries,
                "total": total,
                "extra_subagents": total_subagents,
                "extra_priors": total_priors,
            }, ensure_ascii=False, indent=2))
            return
        for name, agent_ids in grouped.items():
            expanded, extra_subs, prior_map, extra_priors = expanded_by_agent[name]
            selected_set = set(agent_ids)
            suffix = _extra_suffix(len(extra_subs), len(extra_priors))
            print(f"[dry-run] {name}: would purge {len(agent_ids)} session(s){suffix}")
            for sid in agent_ids:
                print(f"  {sid}")
                for prior in prior_map.get(sid, ()):
                    if prior not in selected_set:
                        print(f"    └─ history: {prior}")
                for sub in expanded.get(sid, ()):
                    if sub not in selected_set:
                        print(f"    └─ subagent: {sub}")
        suffix = _extra_suffix(total_subagents, total_priors)
        print(f"[dry-run] nothing deleted; rerun without --dry-run to purge {total} session(s){suffix}")
        return
    if bulk or used_prefix:
        if args.yes:
            extra_subagents, extra_priors = 0, 0
        else:
            _, extra_subagents, extra_priors = _expand_grouped(grouped)
        if not _confirm_bulk(total, args, extra_subagents=extra_subagents, extra_priors=extra_priors):
            print("aborted: nothing deleted")
            return

    exit_code = 0
    try:
        for name, agent_ids in grouped.items():
            print(f"-- {name}: {len(agent_ids)} session(s) --")
            code = PROVIDERS[name].purge(
                agent_ids,
                force=args.force,
                terminate_holders=args.terminate_holders,
                note=print,
            )
            exit_code = max(exit_code, code)
    except sqlite3.Error as exc:
        raise _sqlite_error(exc) from exc
    except RuntimeError as exc:
        raise _CLI_ERROR(str(exc)) from exc
    if exit_code:
        raise SystemExit(exit_code)


def command_session_gc(args) -> None:
    if getattr(args, "json", False) and not args.dry_run:
        raise _CLI_ERROR("--json on `session gc` requires --dry-run")
    selected = _selected_agents(args)
    older_than = _parse_since(args.older_than, "--older-than") if args.older_than else None
    try:
        if args.dry_run:
            if getattr(args, "json", False):
                data = gc_domain.preview_data(selected, older_than=older_than, force=args.force)
                print(json.dumps(data, ensure_ascii=False, indent=2))
                return
            gc_domain.preview(selected, older_than=older_than, note=print, force=args.force)
            return
        code = gc_domain.run(selected, older_than=older_than, note=print, force=args.force)
    except RuntimeError as exc:
        raise _CLI_ERROR(str(exc)) from exc
    if code:
        raise SystemExit(code)


def command_session_set_provider(args) -> None:
    filters = _session_filters(args)
    if args.ids and filters:
        raise _CLI_ERROR(
            "explicit session ids cannot be combined with selection filters "
            "(the target profile is now --provider-profile)"
        )
    if not args.ids and "profile" not in filters and "model_provider" not in filters:
        raise _CLI_ERROR("specify Codex session ids or select sessions with --from-provider / --profile")
    ids = []
    prefix_pool = None
    for raw in args.ids:
        sid, hint = normalize_session_id(raw)
        if not is_uuid(sid):
            if _SHORT_HEX_RE.match(sid):
                if len(sid) < _DESTRUCTIVE_MIN_PREFIX:
                    raise _CLI_ERROR(
                        f"short prefix {raw!r} is too short for set-provider "
                        f"(require at least {_DESTRUCTIVE_MIN_PREFIX} characters or a full UUID)"
                    )
                if prefix_pool is None:
                    prefix_pool = _discover_for_prefix(["codex"], strict=True)
                sid, hint = resolve_session_ref(
                    raw, agent="codex", pool=prefix_pool,
                    min_prefix_len=_DESTRUCTIVE_MIN_PREFIX, action="set-provider",
                )
                print(f"resolved prefix {raw!r} -> codex:{sid}")
            else:
                raise _CLI_ERROR(
                    f"invalid session id: {raw} (expect UUID, >=8-char unique prefix, or codex://threads/<uuid>; "
                    "set-provider applies to codex threads only)"
                )
        owners = _detect_owner(sid, hint)
        if not owners:
            raise _CLI_ERROR(f"session {sid} not found in the codex store")
        if owners != ["codex"]:
            raise _CLI_ERROR(
                f"session {sid} belongs to {'/'.join(owners)}; "
                "set-provider applies to codex threads only"
            )
        if sid not in ids:
            ids.append(sid)
    try:
        if not args.ids:
            sessions = codex_provider.discover(include_archived=False, strict_catalog="visibility" in filters)
            ids = [info.session_id for info in _filter_sessions(sessions, require_project_match=True, **filters)]
            if not ids:
                print("result: OK — no matching Codex sessions to update")
                return
            if any(not is_uuid(sid) for sid in ids):
                raise _CLI_ERROR("invalid Codex session id in selected sessions")
        code = codex_provider.set_provider(
            ids,
            provider=args.provider,
            profile=args.provider_profile,
            model=args.model,
            force=args.force,
            note=print,
        )
    except sqlite3.Error as exc:
        raise _sqlite_error(exc) from exc
    except RuntimeError as exc:
        raise _CLI_ERROR(str(exc)) from exc
    if code:
        raise SystemExit(code)


def command_session_refresh(args) -> None:
    if args.restart_app and sys.platform != "darwin":
        raise _CLI_ERROR("--restart-app requires macOS; omit it to refresh local records")
    apps = set(args.app or [])
    if not apps:
        raise _CLI_ERROR("specify what to refresh: " + " or ".join(f"--app {app}" for app in REFRESH_APPS))
    try:
        if "chatgpt" in apps:
            codex_provider.refresh_chatgpt(restart_app=args.restart_app, note=print)
        if "claude-desktop" in apps:
            claude_provider.refresh_desktop(restart_app=args.restart_app, note=print)
        if "antigravity" in apps:
            antigravity_provider.refresh_desktop(restart_app=args.restart_app, note=print)
    except sqlite3.Error as exc:
        raise _sqlite_error(exc) from exc
    except RuntimeError as exc:
        raise _CLI_ERROR(str(exc)) from exc


def register(sub, formatter, cli_error) -> None:
    global _CLI_ERROR
    _CLI_ERROR = cli_error

    session = sub.add_parser(
        "session",
        help="跨 Agent 的本机会话管理（列出 / 详情 / 恢复 / 清理 / 回收 / 刷新）",
        description=(
            "管理本机的 Codex CLI、Claude Code 和 Antigravity（桌面版、CLI、IDE）会话。"
            "支持短 ID 前缀匹配，所有批量删除均建议先加 --dry-run 预览。"
        ),
        formatter_class=formatter,
        add_help=False,  # 域级 -h 由宿主 bin/devflow-cli 统一挂载
    )
    # 供 `devflow-cli guide` 汇总的场景速查；域级 `--help` 只展示精选示例。
    session.scenarios = [
        ("看本机最近有哪些会话", "session list --since 7d"),
        ("找出超过 30 天未活跃或大体积的会话", "session list --older-than 30d --sort size"),
        ("按关键词搜索会话", "session list -q <KEYWORD>"),
        ("查看单条会话详情（支持短前缀 ID）", "session show <ID>"),
        ("一键恢复某个会话（自动匹配客户端和 profile）", "session resume <ID>"),
        ("彻底删掉几个会话（含缓存与日志残留）", "session purge <ID>..."),
        ("先看看会删掉哪些，不动手", "session purge --agent <AGENT> --older-than 30d --dry-run"),
        ("清空某个 Agent 的全部会话", "session purge --all --agent <AGENT> --dry-run"),
        ("Claude Desktop 面板里有失效条目", "session refresh --app claude-desktop"),
        ("Claude Desktop 删过的会话，CLI 还能 resume", "session purge --desktop-deleted --dry-run"),
        ("ChatGPT Desktop 列表与云端对不上", "session refresh --app chatgpt"),
        ("清理 Antigravity 会话列表里的失效条目", "session refresh --app antigravity"),
        ("ChatGPT Desktop 报 provider 找不到", "session set-provider <ID>"),
        ("清磁盘：回收无主残留与过期缓存", "session gc --older-than 30d --dry-run"),
    ]
    session.domain_examples = [
        ("devflow-cli session list --since 7d", "看最近 7 天的会话"),
        ("devflow-cli session list --sort size --group-by agent", "按客户端分组、按体积找大户"),
        ("devflow-cli session show 829f193c", "用短前缀看单条会话完整详情"),
        ("devflow-cli session resume 01a2ca90", "一键恢复会话（自动带 profile）"),
        ("devflow-cli session purge --agent codex --older-than 30d --dry-run", "预览清理 30 天前的旧会话"),
        ("devflow-cli session gc --older-than 30d --dry-run", "预览回收无主残留与过期缓存"),
    ]
    session_sub = session.add_subparsers(dest="session_command")

    # ---- list ----
    session_list = session_sub.add_parser(
        "list",
        help="按项目或 Agent 列出会话，默认折叠 subagent",
        description="列出本机 Claude Code / Codex / Antigravity 会话，默认按项目分组、折叠 subagent，并在页脚给出健康度诊断建议。",
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli session list
  devflow-cli session list --group-by agent --sort size
  devflow-cli session list --older-than 30d
  devflow-cli session list -q Meego
  devflow-cli session list --agent codex --include-subagents
  devflow-cli session list --since 7d --json""",
    )
    list_filter_g = session_list.add_argument_group("筛选条件")
    _add_agent_option(list_filter_g, "只列出指定 Agent 的会话；不给则列出全部")
    _add_session_filters(list_filter_g)
    list_view_g = session_list.add_argument_group("排序与展示")
    list_view_g.add_argument(
        "--group-by", choices=("project", "agent"), default="project",
        help="分组维度：project（按项目，默认）或 agent（按客户端）",
    )
    list_view_g.add_argument(
        "--sort", choices=("time", "size"), default="time",
        help="排序方式：time（最近更新优先，默认）或 size（占用体积降序）",
    )
    list_view_g.add_argument(
        "--include-subagents", action="store_true",
        help="树状展开主会话派生的 subagent（默认折叠到计数与体积中）",
    )
    list_view_g.add_argument("--verbose", action="store_true", help="显示 profile 来源、历史快照 ID 与首尾预览")
    list_view_g.add_argument(
        "--preview-chars", type=int, default=120, metavar="N", help="首尾预览字符数（默认 120）"
    )
    list_view_g.add_argument("--json", action="store_true", help="输出结构化 JSON")
    session_list.set_defaults(func=command_session_list)

    # ---- show ----
    session_show = session_sub.add_parser(
        "show",
        help="查看单条会话的完整详情（支持短前缀 ID）",
        description="展示单条会话的元信息、存储路径、subagent 子树、历史快照、首尾预览与常用操作命令。",
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli session show 829f193c
  devflow-cli session show 01a2ca90-f6a5-7821-8d5c-3d52147d0434 --json""",
    )
    session_show.add_argument("id", metavar="ID", help="会话 UUID、唯一短前缀或 codex://threads/<uuid>")
    _add_agent_option(session_show, "消歧用的客户端名称", action=_SingleAgent)
    session_show.add_argument(
        "--preview-chars", type=int, default=300, metavar="N", help="首尾预览字符数（默认 300）"
    )
    session_show.add_argument("--json", action="store_true", help="输出结构化 JSON")
    session_show.set_defaults(func=command_session_show)

    # ---- resume ----
    session_resume = session_sub.add_parser(
        "resume",
        help="一键恢复会话（自动匹配客户端、工作目录和 Codex profile）",
        description="按会话 ID 或唯一短前缀定位所属客户端，自动切换到原工作目录并调用 claude / codex / agy 恢复会话。",
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli session resume 01a2ca90
  devflow-cli session resume 829f193c --dry-run""",
    )
    session_resume.add_argument("id", metavar="ID", help="会话 UUID、唯一短前缀或 codex://threads/<uuid>")
    _add_agent_option(session_resume, "消歧用的客户端名称", action=_SingleAgent)
    session_resume.add_argument("--dry-run", action="store_true", help="只打印将执行的恢复命令，不启动客户端")
    session_resume.add_argument("--json", action="store_true", help="配合 --dry-run 输出结构化 JSON")
    session_resume.set_defaults(func=command_session_resume)

    # ---- purge ----
    session_purge = session_sub.add_parser(
        "purge",
        help="永久删除会话，并清理本机残留",
        description=(
            "永久删除会话（转录、SQLite 行、桌面应用缓存和日志残留），删除后不可恢复。"
            "支持完整 UUID、唯一短前缀或 codex://threads/<uuid>。退出码 2 表示仍有字面 ID 引用残留。"
        ),
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli session purge --dry-run 01a2ca90 829f193c     # 用短前缀预览删除
  devflow-cli session purge --agent codex --older-than 30d --dry-run
  devflow-cli session purge --force 01a01234-...            # 自动退出并重开占用应用
  devflow-cli session purge --all --agent claude --keep <ID>
  devflow-cli session purge --desktop-deleted --dry-run --json""",
    )
    purge_target_g = session_purge.add_argument_group("目标选择")
    purge_target_g.add_argument(
        "ids", nargs="*", metavar="ID",
        help="会话 ID：UUID、唯一短前缀或 codex://threads/<uuid>",
    )
    _add_agent_option(
        purge_target_g,
        "指定 Agent；不给 ID 时批量删除匹配的未归档会话（加 --all 包含归档）",
        action=_SingleAgent,
    )
    purge_target_g.add_argument(
        "--all", action="store_true",
        help="包含已归档会话（必须配合 --agent，不能和显式 ID 同时使用）",
    )
    purge_target_g.add_argument(
        "--keep", action="append", default=[], metavar="ID",
        help="配合 --agent 批量删除时保留该主会话（支持短前缀，可重复）",
    )
    purge_target_g.add_argument(
        "--desktop-deleted", action="store_true",
        help="删除在 Claude Desktop 里已删、但本机转录仍在的 Claude 会话",
    )

    purge_filter_g = session_purge.add_argument_group("筛选条件（配合 --agent 批量删除）")
    _add_session_filters(purge_filter_g)
    purge_filter_g.add_argument(
        "--preview-chars", type=int, default=120, metavar="N",
        help="配合 -q/--query 时读取的首尾预览字符数（默认 120，与 session list 一致）",
    )

    purge_ctrl_g = session_purge.add_argument_group("安全与进程控制")
    purge_ctrl_g.add_argument("--dry-run", action="store_true", help="只列出将删除的会话与关联项，不做任何改动")
    purge_ctrl_g.add_argument("--json", action="store_true", help="配合 --dry-run 输出结构化 JSON 预览")
    purge_ctrl_g.add_argument("--yes", "-y", action="store_true", help="批量删除时跳过交互确认（脚本里必须加）")
    purge_ctrl_g.add_argument(
        "--force", action="store_true",
        help="先退出占用会话的 ChatGPT、Antigravity 或 Antigravity IDE，删除后重新打开",
    )
    purge_ctrl_g.add_argument(
        "--terminate-holders", action="store_true",
        help="结束占用目标文件的进程（不会结束本进程及其父进程）",
    )
    session_purge.set_defaults(func=command_session_purge)

    # ---- gc ----
    session_gc = session_sub.add_parser(
        "gc",
        help="回收无主的会话残留（加 --older-than 还回收过期缓存）",
        description=(
            "回收 purge 够不到的残留：A 档无主衍生物（默认）+ B 档按时间裁剪的过期缓存与日志（加 --older-than）。"
            "永不碰 C 档真相源与审计记录。"
        ),
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli session gc --dry-run
  devflow-cli session gc --dry-run --json
  devflow-cli session gc --agent codex --older-than 30d
  devflow-cli session gc --force""",
    )
    gc_scope_g = session_gc.add_argument_group("回收范围")
    _add_agent_option(gc_scope_g, "只回收这个 Agent 的残留；不给则回收全部")
    gc_scope_g.add_argument(
        "--older-than", dest="older_than", metavar="AGE",
        help="同时回收早于 Nd/Nh/Nm 的缓存和日志，例如 30d",
    )
    gc_ctrl_g = session_gc.add_argument_group("预览与控制")
    gc_ctrl_g.add_argument("--dry-run", action="store_true", help="只列出将回收的条目和大小，不做任何改动")
    gc_ctrl_g.add_argument("--json", action="store_true", help="配合 --dry-run 输出结构化 JSON 预览")
    gc_ctrl_g.add_argument(
        "--force", action="store_true",
        help="若 ChatGPT / Antigravity / Antigravity IDE 正在运行阻挡清理，先退出再回收并重新打开",
    )
    session_gc.set_defaults(func=command_session_gc)

    # ---- set-provider ----
    session_set_provider = session_sub.add_parser(
        "set-provider",
        help=f"改写 Codex 会话保存的模型服务商（默认 {codex_provider.DEFAULT_PROVIDER}）",
        description=(
            "改写 Codex 会话库、桌面目录和 rollout 文件头里保存的服务商（provider），同步更新其派生 subagent。"
            "目标服务商必须在当前 Codex 配置里定义过。"
        ),
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli session set-provider 01a2ca90
  devflow-cli session set-provider --from-provider custom --provider openai
  devflow-cli session set-provider --profile custom --provider openai --force""",
    )
    sp_target_g = session_set_provider.add_argument_group("目标会话")
    sp_target_g.add_argument(
        "ids", nargs="*", metavar="ID",
        help="Codex 会话 ID（UUID、唯一短前缀或 codex://threads/<uuid>）；不给时配合筛选条件批量改写",
    )
    sp_filter_g = session_set_provider.add_argument_group("筛选条件")
    _add_session_filters(sp_filter_g, "set-provider")
    sp_write_g = session_set_provider.add_argument_group("写入参数")
    sp_write_g.add_argument(
        "--provider", default=codex_provider.DEFAULT_PROVIDER,
        help=f"要写入的服务商名（默认 {codex_provider.DEFAULT_PROVIDER}）",
    )
    sp_write_g.add_argument(
        "--provider-profile", dest="provider_profile", metavar="PROFILE",
        help="目标服务商定义在哪个 Codex profile 配置里",
    )
    sp_write_g.add_argument("--model", help="同时改写保存的模型名")
    sp_write_g.add_argument(
        "--force", action="store_true",
        help="改写前后自动退出并重新打开 ChatGPT；仍有其他会话打开目标 rollout 时照样拒绝",
    )
    session_set_provider.set_defaults(func=command_session_set_provider)

    # ---- refresh ----
    session_refresh = session_sub.add_parser(
        "refresh",
        help="让桌面应用的会话列表与真相源（云端 / CLI）对齐",
        description=(
            "只清缓存，从不碰真相源。支持 chatgpt、claude-desktop、antigravity 三个客户端。"
        ),
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli session refresh --app chatgpt --restart-app
  devflow-cli session refresh --app claude-desktop
  devflow-cli session refresh --app antigravity""",
    )
    session_refresh.add_argument(
        "--app", action="append", choices=REFRESH_APPS, metavar="APP",
        help="要刷新的桌面应用（可重复）：chatgpt / claude-desktop / antigravity",
    )
    session_refresh.add_argument(
        "--restart-app", action="store_true",
        help="先退出应用，刷新后重新打开并等待重新拉取（仅 macOS）",
    )
    session_refresh.set_defaults(func=command_session_refresh)
