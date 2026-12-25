"""Claude Code provider：discover / purge / gc_candidates。

Claude Code 的 session 是纯本地文件，不上传 claude.ai，因此没有云端列表要同步
；Claude Desktop 的
Claude Code 面板只是给本地 session 挂了一层条目文件（见第 6 条）。

purge 清理面（2026-09-03 用真实 session id 全盘 rg 实测得出）：

1. ``~/.claude/projects/<cwd-slug>/<sid>.jsonl``        — transcript 本体；同名目录
   ``<sid>/``（``subagents/agent-*.jsonl`` 子代理转录、``tool-results/``）整目录删
   （2026-09-05 由残留扫描抓出）；同级 ``<sid>.<后缀>`` 侧车文件一并删——目前已知
   ``<sid>.desktop-released.json``（见第 6 条）、``<sid>.jsonl.superseded-*`` /
   ``<sid>.orphaned-*.jsonl``（CLI 自己留的转录备份）
2. ``~/.claude/history.jsonl``                          — 按 ``sessionId`` 字段剔行
3. ``~/.claude/sessions/<pid>.json``（+ 同 pid 的 ``.key``）— 元数据按 ``sessionId`` 匹配删
4. ``~/.claude/session-env/<sid>/``                     — 整目录
5. ``~/.claude/audit/snapshots/*.json``                 — ``events.*.*`` 数组里
   ``"<sid>:toolu_..."`` 前缀项剔除
6. ``~/Library/Application Support/Claude/claude-code-sessions/<org>/<ws>/local_<desktop-id>.json``
   — Claude Desktop 的 Claude Code 面板条目，``cliSessionId`` 字段指向 CLI session；
   删文件并落 ``deleted_<desktop-id>`` 墓碑（内容为毫秒时间戳，与 Desktop 自身删除
   行为一致，防止被内存态写回）。旧布局 ``claude-code-sessions/<sid>/`` 仍顺带删。
   Desktop 面板里「删除」一个对话（2026-09-09 实测）只删条目 + 落墓碑，并在
   transcript 旁写 ``<sid>.desktop-released.json``（``{"v":1,"releasedAt":…,
   "reason":"delete"}``），transcript / history 原封不动，CLI ``--resume`` 仍列出；
   discover 据此把这类 session 标为 ``desktop-deleted``，与从未导入的
   ``local-only`` 区分。Desktop 自身的导入扫描会跳过 cwd 未信任
   （``~/.claude.json`` ``projects[cwd].hasTrustDialogAccepted`` 为假）的 session，
   并把「早于最早墓碑时间戳之后启动的 Desktop 端 session」视为已删除不再列出——
   所以 purge 落的墓碑会参与 Desktop 的判定，这是有意为之。
   两侧对账走 ``refresh_desktop``：Desktop 侧（缓存）动手清失效条目与失效标记，
   CLI 侧（真相源）只列出 desktop-deleted 的 session 并指向
   ``purge --desktop-deleted``，refresh 不删转录
7. ``/tmp/claude-<uid>/*/<sid>/``                       — scratchpad，尽力而为
8. ``~/.claude/file-history/<sid>/``、``tasks/<sid>/``、``uploads/<sid>/`` — 整目录；
   ``debug/<sid>.txt``、``todos/<sid>*.json`` 按名删（2026-09-24 实测：按文件名残留扫描抓出）

shell-snapshots / paste-cache 按时间戳与内容哈希命名、不与 session 绑定，purge 不清
（它们是 gc 的 B 档，见本文件末尾的 ``gc_candidates`` 与 gc.py 的分档说明）。
"""
from __future__ import annotations

import json
import os
import stat
import sys
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Iterable, List, Optional

from . import safety
from .model import (
    GcItem,
    SessionInfo,
    clip,
    dir_size,
    extract_text,
    inside,
    is_uuid,
    jsonl_mentions,
    looks_like_prose,
    older,
    read_tail_lines,
    remove_file,
    remove_tree,
    rewrite_file,
    rewrite_jsonl,
    whole_sessions,
)


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def desktop_sessions_dir() -> Optional[Path]:
    return safety.macos_path(
        "CLAUDE_DESKTOP_SESSIONS_DIR", "Library/Application Support/Claude/claude-code-sessions"
    )


DESKTOP_APP = "Claude"


def _scan_desktop(desktop_dir: Optional[Path], *, strict: bool = False) -> List[tuple]:
    """遍历 Desktop 面板条目 ``local_<desktop-id>.json`` → [(cli sid, path, data)]。"""
    found = []
    if desktop_dir is None:
        return found
    if strict:
        # Path.rglob 会跳过不可读目录；删除筛选必须知道目录是否完整读过。
        def fail_walk(exc):
            raise exc

        try:
            try:
                mode = desktop_dir.stat().st_mode
            except FileNotFoundError:
                return found
            if not stat.S_ISDIR(mode):
                raise NotADirectoryError(str(desktop_dir))
            paths = sorted(
                Path(root) / name
                for root, _dirs, names in os.walk(desktop_dir, onerror=fail_walk)
                for name in names
                if name.startswith("local_") and name.endswith(".json")
            )
        except OSError as exc:
            raise RuntimeError(f"cannot scan Claude Desktop sessions: {desktop_dir}: {exc}") from exc
    else:
        if not desktop_dir.is_dir():
            return found
        paths = sorted(desktop_dir.rglob("local_*.json"))
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if strict:
                raise RuntimeError(f"cannot read Claude Desktop entry: {path}: {exc}") from exc
            continue
        sid = data.get("cliSessionId") if isinstance(data, dict) else None
        if not isinstance(sid, str) or not sid:
            if strict:
                raise RuntimeError(f"invalid Claude Desktop entry cliSessionId: {path}")
            continue
        found.append((sid, path, data))
    return found


def desktop_entries(desktop_dir: Optional[Path]) -> dict:
    """CLI session id → Desktop 条目文件列表（``local_<desktop-id>.json``）。"""
    entries: dict = {}
    for sid, path, _data in _scan_desktop(desktop_dir):
        entries.setdefault(sid, []).append(path)
    return entries


def desktop_titles(desktop_dir: Optional[Path]) -> dict:
    """CLI session id → Desktop 面板里显示的标题（``title`` 字段；list 的标题优先取它，转录 ai-title 只作回退）。"""
    titles: dict = {}
    for sid, _path, data in _scan_desktop(desktop_dir):
        title = data.get("title")
        if isinstance(title, str) and title and sid not in titles:
            titles[sid] = title
    return titles


def _panel_entry_owner(entry: Path) -> Optional[str]:
    """面板条目**现在**指向哪个会话；文件已不在返回 None，读不出来抛 RuntimeError。

    Desktop 可以把同一个条目文件改指到新会话，扫描时读到的归属不能直接拿来删。
    """
    try:
        data = json.loads(entry.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read Claude Desktop entry: {entry}: {exc}") from exc
    sid = data.get("cliSessionId") if isinstance(data, dict) else None
    if not isinstance(sid, str) or not sid:
        raise RuntimeError(f"invalid Claude Desktop entry cliSessionId: {entry}")
    return sid


def _tombstone_path(entry: Path) -> Path:
    return entry.with_name(f"deleted_{entry.stem[len('local_'):]}")


def _tombstone(entry: Path) -> None:
    """按 Desktop 自身的删除方式落墓碑：deleted_<desktop-id>，内容为毫秒时间戳。"""
    marker = _tombstone_path(entry)
    if not marker.exists():
        marker.write_text(str(int(time.time() * 1000)), encoding="utf-8")


def _shares_default_stores() -> bool:
    """当前配置目录是不是默认的 ``~/.claude``。

    Desktop 面板和 ``/tmp/claude-<uid>`` 由所有配置目录共用。``CLAUDE_CONFIG_DIR``
    指向别处时，这里只看得到那个目录的会话，默认目录的会话会被误当成「已不存在」。
    """
    try:
        return claude_home().resolve() == (Path.home() / ".claude").resolve()
    except (OSError, RuntimeError):
        return False


def _orphan_panel_entries(live: set, note) -> tuple:
    """面板条目里对应会话已不在的，返回 (全部条目, [(会话 id, 失效条目文件)])。"""
    entries = desktop_entries(desktop_sessions_dir())
    orphans = [(sid, path) for sid, paths in entries.items() if sid not in live for path in paths]
    if orphans and not os.environ.get("CLAUDE_DESKTOP_SESSIONS_DIR") and not _shares_default_stores():
        note(
            f"warning: CLAUDE_CONFIG_DIR is not ~/.claude; kept {len(orphans)} Claude Desktop panel"
            " entr(ies) whose sessions may live in another config dir"
        )
        orphans = []
    return entries, orphans


def scratchpad_root() -> Optional[Path]:
    override = os.environ.get("CLAUDE_SCRATCHPAD_ROOT")
    if override:
        return Path(override)
    base = Path("/tmp") if sys.platform.startswith("linux") else Path("/private/tmp")
    root = base / f"claude-{os.getuid()}"
    return root if root.is_dir() else None


# --------------------------------------------------------------------------
# discover / list
# --------------------------------------------------------------------------

def _parse_transcript(path: Path, preview_chars: int) -> SessionInfo:
    st = path.stat()
    info = SessionInfo(
        agent="claude",
        session_id=path.stem,
        updated_at=st.st_mtime,
        path=path,
        visibility="local-only",
        size_bytes=st.st_size,
    )
    with path.open(encoding="utf-8", errors="replace") as fh:
        for _ in range(200):
            line = fh.readline()
            if not line:
                break
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not info.title:
                rec_type = record.get("type")
                if rec_type == "custom-title":
                    info.title = clip(record.get("customTitle") or "", preview_chars)
                elif rec_type == "ai-title":
                    info.title = clip(record.get("aiTitle") or "", preview_chars)
            if not info.cwd and record.get("cwd"):
                info.cwd = record["cwd"]
            message = record.get("message") or {}
            if not info.head and record.get("type") == "user" and message.get("role") == "user":
                text = extract_text(message.get("content"))
                if looks_like_prose(text):
                    info.head = clip(text, preview_chars)
            if info.title and info.cwd and info.head:
                break
    tail_custom_title = ""
    tail_ai_title = ""
    for line in reversed(read_tail_lines(path)):
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        rec_type = record.get("type")
        if not tail_custom_title and rec_type == "custom-title":
            tail_custom_title = clip(record.get("customTitle") or "", preview_chars)
        elif not tail_ai_title and rec_type == "ai-title":
            tail_ai_title = clip(record.get("aiTitle") or "", preview_chars)
        message = record.get("message") or {}
        if not info.tail and rec_type in ("user", "assistant") and message.get("role"):
            text = extract_text(message.get("content"))
            if looks_like_prose(text):
                info.tail = clip(text, preview_chars)
        if info.tail and tail_custom_title:
            break
    info.title = tail_custom_title or info.title or tail_ai_title
    return info


RELEASED_SUFFIX = ".desktop-released.json"


def _released_marker(transcript: Path, *, strict: bool = False) -> Optional[dict]:
    """Desktop 释放标记；缺失返回 None，读取失败默认返回 {}，严格模式拒绝。"""
    marker = transcript.with_name(transcript.stem + RELEASED_SUFFIX)
    if not strict and not marker.is_file():
        return None
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        if strict:
            raise RuntimeError(f"cannot read Claude Desktop released marker: {marker}: {exc}") from exc
        return {}
    if strict and (
        not isinstance(record, dict)
        or not isinstance(record.get("reason", "delete"), str)
        or not record.get("reason", "delete")
    ):
        raise RuntimeError(f"invalid Claude Desktop released marker: {marker}")
    return record if isinstance(record, dict) else {}


def _released_by_desktop(transcript: Path, *, strict: bool = False) -> bool:
    """reason 非 delete 的标记不算删除。"""
    record = _released_marker(transcript, strict=strict)
    return record is not None and record.get("reason", "delete") == "delete"


def _subagent_transcripts(transcript: Path) -> List[Path]:
    related_dir = transcript.with_suffix("")
    if related_dir.is_symlink() or not related_dir.is_dir():
        return []
    sub_dir = related_dir / "subagents"
    if sub_dir.is_symlink() or not sub_dir.is_dir():
        return []
    return sorted(p for p in sub_dir.glob("*.jsonl") if not p.is_symlink() and p.is_file())


def _desktop_prior_ids(data: dict, active_sid: str) -> List[str]:
    """从 Claude Desktop 面板条目提取同一条对话的 rewind 历史 CLI session ID。"""
    priors: List[str] = []
    seen = {active_sid}

    def add(value) -> None:
        if isinstance(value, str) and is_uuid(value) and value not in seen:
            seen.add(value)
            priors.append(value)

    raw_priors = data.get("priorCliSessionIds")
    if isinstance(raw_priors, list):
        for item in raw_priors:
            add(item)
    raw_edges = data.get("rewindEdges")
    if isinstance(raw_edges, list):
        for edge in raw_edges:
            if isinstance(edge, dict):
                add(edge.get("parent"))
                add(edge.get("child"))
    return priors


def _prior_ids_for(home: Path, desktop_dir: Optional[Path], ids: Iterable[str]) -> dict:
    """Return {active_sid: [existing_prior_cli_session_ids...]} for Claude Desktop rewind chains."""
    requested = [sid for sid in ids if is_uuid(sid)]
    if not requested:
        return {}
    on_desktop = set()
    by_active: dict = {}
    for active_sid, _path, data in _scan_desktop(desktop_dir):
        on_desktop.add(active_sid)
        priors = _desktop_prior_ids(data, active_sid)
        if priors:
            bucket = by_active.setdefault(active_sid, [])
            for prior_sid in priors:
                if prior_sid not in bucket:
                    bucket.append(prior_sid)
    result = {}
    for sid in requested:
        owned = [
            prior_sid for prior_sid in by_active.get(sid, ())
            if prior_sid not in on_desktop and _transcripts(home, prior_sid)
        ]
        result[sid] = owned
    return result


def expand_prior_ids(ids: Iterable[str]) -> dict:
    """Return {requested_id: [rewind_history_session_ids...]} for purge --dry-run / confirm."""
    return _prior_ids_for(claude_home(), desktop_sessions_dir(), ids)


def expand_purge_ids(ids: Iterable[str]) -> dict:
    """Return {requested_id: [subagent_names...]} for purge --dry-run / confirm."""
    home = claude_home()
    prior_map = _prior_ids_for(home, desktop_sessions_dir(), ids)
    result = {}
    for sid in ids:
        if not is_uuid(sid):
            continue
        chain = [sid, *prior_map.get(sid, ())]
        subs = sorted({
            p.stem
            for member in chain
            for transcript in _transcripts(home, member)
            for p in _subagent_transcripts(transcript)
        })
        result[sid] = subs
    return result


def _transcript_footprint(path: Path) -> tuple[int, List[Path]]:
    """Return (transcript + non-symlink related dir bytes, subagent transcript paths)."""
    sub_paths = _subagent_transcripts(path)
    related_dir = path.with_suffix("")
    related_size = (
        dir_size(related_dir) if related_dir.is_dir() and not related_dir.is_symlink() else 0
    )
    try:
        base_size = path.stat().st_size
    except OSError:
        base_size = 0
    return base_size + related_size, sub_paths


def discover(
    preview_chars: int = 120, include_archived: bool = False, *,
    strict_catalog: bool = False, include_subagents: bool = False,
) -> List[SessionInfo]:
    del include_archived  # Claude 无归档概念
    home = claude_home()
    projects = home / "projects"
    result = []
    if not projects.is_dir():
        return result
    desktop_dir = desktop_sessions_dir()
    on_desktop = set()
    titles = {}
    desktop_priors: dict = {}
    for sid, _path, data in _scan_desktop(desktop_dir, strict=strict_catalog):
        on_desktop.add(sid)
        title = data.get("title")
        if isinstance(title, str) and title and sid not in titles:
            titles[sid] = title
        priors = _desktop_prior_ids(data, sid)
        if priors:
            bucket = desktop_priors.setdefault(sid, [])
            for prior_sid in priors:
                if prior_sid not in bucket:
                    bucket.append(prior_sid)

    transcripts = [p for p in sorted(projects.glob("*/*.jsonl")) if is_uuid(p.stem)]
    disk_sids = {p.stem for p in transcripts}
    # 仅当当前活跃 cliSessionId 在磁盘上存在时，才把它的 rewind 历史快照折叠归并到名下；
    # 另一条独立活跃桌面对话的 cliSessionId 绝不被折叠。
    prior_owner: dict = {}
    active_priors: dict = {}
    for active_sid, priors in desktop_priors.items():
        if active_sid not in disk_sids:
            continue
        owned = []
        for prior_sid in priors:
            if prior_sid in disk_sids and prior_sid not in on_desktop and prior_sid not in prior_owner:
                prior_owner[prior_sid] = active_sid
                owned.append(prior_sid)
        if owned:
            active_priors[active_sid] = owned

    prior_paths_by_owner: dict = {}
    for path in transcripts:
        owner = prior_owner.get(path.stem)
        if owner is not None:
            prior_paths_by_owner.setdefault(owner, []).append(path)

    for path in transcripts:
        if path.stem in prior_owner:
            continue
        try:
            info = _parse_transcript(path, preview_chars)
        except FileNotFoundError:
            continue
        total_size, sub_paths = _transcript_footprint(path)
        prior_paths = prior_paths_by_owner.pop(info.session_id, [])
        if prior_paths:
            info.prior_session_ids = list(active_priors.get(info.session_id, ()))
            for prior_path in prior_paths:
                p_size, p_subs = _transcript_footprint(prior_path)
                total_size += p_size
                sub_paths.extend(p_subs)
        info.subagent_ids = sorted({p.stem for p in sub_paths})
        info.subagent_count = len(info.subagent_ids)
        sub_total = 0
        for sub_path in sub_paths:
            try:
                sub_total += sub_path.stat().st_size
            except OSError:
                continue
        info.size_bytes = max(0, total_size - sub_total) if include_subagents else total_size
        if info.session_id in on_desktop:
            info.visibility = "desktop+local"
            info.desktop_title = clip(titles.get(info.session_id, ""), preview_chars)
            # 只展示一个名字，面板名优先：Desktop 发起的会话几乎都没有转录 ai-title，
            # 而面板名是用户在 Desktop 侧栏天天看到的那个；转录 ai-title / custom-title 只作回退。
            info.title = info.desktop_title or info.title
        elif _released_by_desktop(path, strict=strict_catalog):
            info.visibility = "desktop-deleted"
        result.append(info)
        if include_subagents:
            for sub_path in sub_paths:
                try:
                    sub_info = _parse_transcript(sub_path, preview_chars)
                except FileNotFoundError:
                    continue
                sub_info.is_subagent = True
                sub_info.parent_id = info.session_id
                sub_info.cwd = sub_info.cwd or info.cwd
                sub_info.visibility = "local-only"
                result.append(sub_info)
    return result


def desktop_deleted(found: List[SessionInfo]) -> tuple:
    """Desktop 里删过的会话：(可以整条清掉的，每个 id 一条；只有一部分转录被标成已删除的 id)。

    同一个 id 可以在几个项目目录里各有一份转录，purge 按 id 会全部删掉：只要还有一份
    没被标成已删除，就不算。
    """
    return whole_sessions(found, [info for info in found if info.visibility == "desktop-deleted"])


def _transcripts(home: Path, session_id: str) -> List[Path]:
    projects = home / "projects"
    if not projects.is_dir():
        return []
    return sorted(projects.glob(f"*/{session_id}.jsonl"))


_NAMED_DIRS = ("file-history", "tasks", "uploads")


def _named_files(home: Path, session_id: str) -> List[Path]:
    """不在 projects/ 下、但以 sid 命名的单文件衍生物（debug 日志、todo 列表）。"""
    found = [home / "debug" / f"{session_id}.txt"]
    todos = home / "todos"
    if todos.is_dir():
        found.extend(sorted(todos.glob(f"{session_id}*.json")))
    return [p for p in found if p.is_file()]


def _sidecars(home: Path, session_id: str) -> List[Path]:
    """transcript 同级的 ``<sid>.<后缀>`` 文件（released 标记、superseded/orphaned 备份）。"""
    projects = home / "projects"
    if not projects.is_dir():
        return []
    return sorted(
        p for p in projects.glob(f"*/{session_id}.*")
        if p.is_file() and p.name != f"{session_id}.jsonl"
    )


def owns_session(session_id: str) -> bool:
    return bool(_transcripts(claude_home(), session_id))


# --------------------------------------------------------------------------
# purge
# --------------------------------------------------------------------------

def _purge_session_metadata(home: Path, ids: List[str]) -> None:
    """sessions/<pid>.json 按 sessionId 匹配删除，连同同 pid 的 .key 文件。"""
    sessions_dir = home / "sessions"
    if not sessions_dir.is_dir():
        return
    for meta in sessions_dir.glob("*.json"):
        try:
            record = json.loads(meta.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, ValueError, OSError):
            continue
        if not isinstance(record, dict) or record.get("sessionId") not in ids:
            continue
        pid_prefix = meta.stem + "."
        meta.unlink(missing_ok=True)
        for sibling in sessions_dir.glob(f"{pid_prefix}*"):
            sibling.unlink(missing_ok=True)


def _purge_audit_snapshots(home: Path, ids: List[str]) -> None:
    """audit/snapshots/*.json 的 events.*.* 数组里剔除 "<sid>:..." 项。"""
    snapshots = home / "audit" / "snapshots"
    if not snapshots.is_dir():
        return
    prefixes = tuple(f"{sid}:" for sid in ids)

    def without_targets(raw: bytes) -> Optional[bytes]:
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        events = data.get("events") if isinstance(data, dict) else None
        if not isinstance(events, dict):
            return None
        changed = False
        for group in events.values():
            if not isinstance(group, dict):
                continue
            for key, entries in group.items():
                if not isinstance(entries, list):
                    continue
                kept = [
                    item for item in entries
                    if not (isinstance(item, str) and item.startswith(prefixes))
                ]
                if len(kept) != len(entries):
                    group[key] = kept
                    changed = True
        return json.dumps(data, ensure_ascii=False).encode() if changed else None

    for path in snapshots.glob("*.json"):
        try:
            rewrite_file(path, without_targets)
        except (PermissionError, RuntimeError):
            continue  # 读不了、或一直有人在写的文件由最后的残留扫描报告


def purge(
    ids: List[str],
    force: bool = False,
    terminate_holders: bool = False,
    note=print,
) -> int:
    """彻底删除 Claude Code session；返回退出码（0 干净 / 2 有残留字面量）。

    直接执行删除。force 只对 codex（重启 ChatGPT）有意义，Claude 侧无
    Desktop App，仅为 provider 同签名而保留。
    """
    del force
    home = claude_home()
    desktop_dir = desktop_sessions_dir()
    scratch = scratchpad_root()
    requested = list(dict.fromkeys(ids))
    prior_map = _prior_ids_for(home, desktop_dir, requested)
    extra_priors = sorted({p for ps in prior_map.values() for p in ps} - set(requested))
    ids = requested + extra_priors
    # 坏文件、正被别人写着的文件，要在删除任何东西之前报错
    history = home / "history.jsonl"
    if jsonl_mentions(history, "sessionId", ids):
        safety.refuse_other_writers(history)

    transcripts = [p for sid in ids for p in _transcripts(home, sid)]
    sidecars = [p for sid in ids for p in _sidecars(home, sid)]
    named_files = [p for sid in ids for p in _named_files(home, sid)]
    on_desktop = desktop_entries(desktop_dir)
    desktop_files = [p for sid in ids for p in on_desktop.get(sid, [])]
    desktop_tombstones = {_tombstone_path(entry) for entry in desktop_files}
    if desktop_dir is not None:
        for sid in ids:
            desktop_tombstones.update(desktop_dir.rglob(f"deleted_{sid}"))
    if (
        desktop_files
        and not os.environ.get("CLAUDE_DESKTOP_SESSIONS_DIR")
        and safety.app_running(DESKTOP_APP)
    ):
        note(
            f"warning: {DESKTOP_APP} Desktop is running; its Claude Code panel may"
            " re-list a purged session until restarted"
        )
    extra_dirs = []  # (目录, 它所属的存储目录)
    related_bases = [home / "session-env", *(home / d for d in _NAMED_DIRS)]
    if desktop_dir is not None:
        related_bases.append(desktop_dir)
    for sid in ids:
        extra_dirs.extend((p, home / "projects") for p in (home / "projects").glob(f"*/{sid}") if p.is_dir())
        for base in related_bases:
            candidate = base / sid
            if candidate.is_dir():
                extra_dirs.append((candidate, base))
        if scratch is not None:
            extra_dirs.extend((p, scratch) for p in scratch.glob(f"*/{sid}") if p.is_dir())

    # 持有者探测会跟随链接。只会删除链接本身、或无法安全删除的文件，不得据此结束进程。
    holders = safety.find_holders([
        p for p in transcripts if not p.is_symlink() and inside(p, home) and p.is_file()
    ])
    # A live Claude process can close its transcript between writes. A registry
    # PID alone is insufficient evidence to send a signal after PID reuse.
    for meta in (home / "sessions").glob("*.json"):
        if not meta.stem.isascii() or not meta.stem.isdecimal():
            continue
        pid = int(meta.stem)
        if pid <= 0 or pid in holders or not _pid_alive(pid):
            continue
        try:
            record = json.loads(meta.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (ValueError, OSError) as exc:
            raise RuntimeError(f"cannot verify live Claude session metadata: {meta}") from exc
        if isinstance(record, dict) and record.get("sessionId") in ids:
            raise RuntimeError(f"target is registered to live pid={pid}; close the owning Claude session first")
    prior_suffix = f" (including {len(extra_priors)} rewind history snapshot(s))" if extra_priors else ""
    note(
        f"targets: {len(ids)} session(s){prior_suffix} · {len(transcripts)} transcript(s)"
        f" · {len(desktop_files)} desktop panel entr{'y' if len(desktop_files) == 1 else 'ies'}"
        f" · {len(extra_dirs)} related dir(s) · {len(sidecars) + len(named_files)} sidecar file(s)"
        f" · {len(holders)} held open by another process"
    )
    for pid in holders:
        note(f"holder pid={pid} command={safety.describe_pid(pid)}")

    if holders:
        if not terminate_holders:
            raise RuntimeError(
                "target is open; close the owning claude session or add --terminate-holders"
            )
        for pid in holders:
            if safety.is_ancestor_pid(pid):
                raise RuntimeError(
                    f"refusing to terminate ancestor PID {pid}; run from another terminal"
                )
        safety.terminate_pids(holders, note)

    kept = []
    # projects/<slug> 可能是指向别处的链接，那边同名的文件不是 Claude 的
    session_files = [(path, home / "projects") for path in transcripts + sidecars]
    session_files += [(path, path.parent) for path in named_files]
    for path, root in session_files:
        try:
            remove_file(path, root)
        except OSError as exc:
            note(f"!! file not removed: {exc}")
            kept.append(path)
    for directory, root in extra_dirs:
        try:
            remove_tree(directory, root)
        except OSError as exc:
            note(f"!! related dir not removed: {exc}")
            kept.append(directory)
    for entry in desktop_files:
        try:
            owner = _panel_entry_owner(entry)
        except RuntimeError as exc:
            note(f"!! panel entry not removed: {exc}")
            kept.append(entry)
            continue
        if owner is None or owner in ids:
            entry.unlink(missing_ok=True)
            _tombstone(entry)
        else:
            note(f"kept panel entry {entry.name}: it now belongs to session {owner}")

    rewrite_jsonl(history, "sessionId", ids)
    _purge_session_metadata(home, ids)
    _purge_audit_snapshots(home, ids)

    unreadable: set = set()
    roots = [home, desktop_dir] if desktop_dir is not None else [home]
    residual = [
        path for path in safety.residual_scan(ids, roots, unreadable)
        if Path(path) not in desktop_tombstones
    ]
    own_left = (
        safety.report_residual(
            note, residual, ids, own_files=transcripts + sidecars + named_files, unreadable=unreadable,
        )
        if residual else False
    )
    safety.report_unreadable(note, unreadable)
    if own_left or kept:
        note(
            f"result: INCOMPLETE — {len(ids)} session(s) still have files of their own"
            " in claude's local store (marked !! above); close the owning session and rerun"
        )
        return 2
    if unreadable:
        note(
            f"result: UNVERIFIED — cleanup ran for {len(ids)} session(s) but some paths could not"
            " be read back; inspect the unreadable paths and rerun purge to confirm"
        )
        return 2
    if residual:
        note(
            f"result: OK — {len(ids)} session(s) removed from claude's local store;"
            f" {len(residual)} other file(s) still mention the id (listed above, exit 2;"
            " typically the session that ran this purge)"
        )
        return 2
    note(
        f"result: OK — {len(ids)} session(s) removed from claude's local store;"
        " no local file mentions the id any more"
    )
    return 0


# --------------------------------------------------------------------------
# refresh（Desktop 面板 ↔ CLI 转录两侧对账）
# --------------------------------------------------------------------------

def refresh_desktop(restart_app: bool = False, note=print) -> int:
    """对账 Claude Desktop 面板与 CLI 转录，返回退出码（恒 0；拒绝执行走异常）。

    Desktop 方向是缓存侧，直接动手：面板条目指向的转录已不在 → 删条目 + 墓碑
    （同 gc，但 Desktop 运行中可用 --restart-app 退出/拉起，而不是跳过）；
    转录已不在的 ``<sid>.desktop-released.json`` → 删。
    CLI 方向是真相源侧，只报告：Desktop 删过、转录还在的 session 列出来并指向
    ``purge --desktop-deleted``。refresh 的契约是不碰真相源，删转录必须显式走 purge。
    """
    home = claude_home()
    live = _live_sessions(home)
    if live is None:
        raise RuntimeError(f"claude projects dir missing: {home / 'projects'}")

    entries, orphan_entries = _orphan_panel_entries(live, note)
    orphan_markers = []
    for marker in sorted((home / "projects").glob(f"*/*{RELEASED_SUFFIX}")):
        sid = marker.name[: -len(RELEASED_SUFFIX)]
        if is_uuid(sid) and sid not in live:
            orphan_markers.append(marker)
    deleted, _partly = desktop_deleted(discover())
    note(
        f"desktop: {len(entries)} panel entr{'y' if len(entries) == 1 else 'ies'}"
        f" · {len(orphan_entries)} orphan (transcript gone)"
        f" · {len(orphan_markers)} orphan released marker(s)"
    )
    note(f"cli: {len(deleted)} session(s) deleted in Claude Desktop but still resumable")

    is_real_dir = not os.environ.get("CLAUDE_DESKTOP_SESSIONS_DIR")
    app_was_running = is_real_dir and orphan_entries and safety.app_running(DESKTOP_APP)
    if app_was_running:
        # 删条目还不够：Desktop 的内存态会写回，必须先退出（同 purge / gc 的告警原因）
        if not restart_app:
            raise RuntimeError(
                f"{DESKTOP_APP} Desktop is running; close it first or add --restart-app"
            )
    # 退出的 App 登记在 stack 上：离开 with 时（含抛错）重新打开，打不开只告警
    with ExitStack() as stack:
        if app_was_running:
            note(f"quitting {DESKTOP_APP}")
            if not safety.quit_app(DESKTOP_APP):
                raise RuntimeError(f"{DESKTOP_APP} Desktop did not quit")
            stack.callback(safety.reopen_app, DESKTOP_APP, note)

        # 退出 App 期间可能有会话重新出现，删每一条之前都重新确认
        removed_entries = removed_markers = 0
        for sid, entry in orphan_entries:
            if not _panel_entry_orphaned(home, sid, entry):
                note(f"kept panel entry {entry.name}: it is in use again")
                continue
            entry.unlink(missing_ok=True)
            _tombstone(entry)
            removed_entries += 1
            note(f"removed panel entry {entry.name} (+ tombstone)")
        for marker in orphan_markers:
            if not _session_gone(home, marker.name[: -len(RELEASED_SUFFIX)]):
                note(f"kept marker {marker.name}: its session exists again")
                continue
            try:
                remove_file(marker, home / "projects")
            except OSError as exc:
                note(f"kept marker {marker.name}: {exc}")
                continue
            removed_markers += 1
            note(f"removed orphan marker {marker.name}")

    home_str = str(Path.home())
    for info in deleted:
        record = (_released_marker(info.path) if info.path else None) or {}
        released = record.get("releasedAt") or "?"
        cwd = (info.cwd or "").replace(home_str, "~", 1)
        note(
            f"desktop-deleted {info.session_id} · {info.title or '(untitled)'}"
            f" · {cwd} · released {released}"
        )
    if deleted:
        note("to drop them from the CLI as well: devflow-cli session purge --desktop-deleted")
    note(
        f"result: OK — desktop: {removed_entries} entr{'y' if removed_entries == 1 else 'ies'}"
        f" + {removed_markers} marker(s) removed; cli: {len(deleted)} session(s)"
        f" awaiting purge --desktop-deleted"
    )
    return 0


# --------------------------------------------------------------------------
# gc（回收无主 / 过期衍生物；分档定义见 gc.py 模块 docstring）
# --------------------------------------------------------------------------

# B 档：按 mtime 裁的时效性缓存目录（不绑定 session，只有「多旧算旧」）
_STALE_DIRS = ("shell-snapshots", "paste-cache", "backups", "debug")


def _listing(directory: Path) -> List[Path]:
    """目录内容；不存在算空，读不了抛 RuntimeError。

    ``Path.glob`` 会静默跳过读不了的目录，漏掉的会话就会被当成已经不在。
    """
    try:
        return list(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError) as exc:
        if directory.is_symlink():  # 链接的目标不见了，不等于没有会话
            raise RuntimeError(f"cannot list {directory}: {exc}") from exc
        return []
    except OSError as exc:
        raise RuntimeError(f"cannot list {directory}: {exc}") from exc


def _live_sessions(home: Path) -> Optional[set]:
    """活 session 集合 = ``projects/*/<sid>.jsonl`` ∪ 运行中进程登记的 session。

    刚启动的 session 还没写转录，只能从 ``sessions/<pid>.json`` 认出来。进程活着
    但登记读不出、或里面没有 session id 时抛 RuntimeError：不知道它是哪个 session，就不能判谁无主。
    有项目目录读不了时同样抛 RuntimeError。
    ``projects/`` 不存在时返回 None：那不是「一个活 session 都没有」，而是
    「判定不出来」——此时整个 claude 侧 gc 跳过，不能把全部衍生物当无主。
    """
    projects = home / "projects"
    if not projects.is_dir():
        return None
    live = {
        path.stem for slug in _listing(projects) for path in _listing(slug)
        if path.suffix == ".jsonl" and is_uuid(path.stem)
    }
    for meta in _listing(home / "sessions"):
        if meta.suffix != ".json" or not meta.stem.isascii() or not meta.stem.isdecimal() or not _pid_alive(int(meta.stem)):
            continue
        try:
            record = json.loads(meta.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"cannot read live Claude session metadata: {meta}") from exc
        sid = record.get("sessionId") if isinstance(record, dict) else None
        if not isinstance(sid, str) or not sid:
            raise RuntimeError(f"live Claude session metadata has no sessionId: {meta}")
        live.add(sid)
    return live


def _session_gone(home: Path, session_id: str) -> bool:
    """删除前再问一次：这个会话现在仍然不存在吗？判断不出来抛 RuntimeError。"""
    live = _live_sessions(home)
    if live is None:
        raise RuntimeError(f"claude projects dir missing: {home / 'projects'}")
    return session_id not in live


def _panel_entry_orphaned(home: Path, session_id: str, entry: Path) -> bool:
    """删除前再问一次：条目还指着这个会话，并且这个会话仍然不存在吗？"""
    return _panel_entry_owner(entry) == session_id and _session_gone(home, session_id)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # 别人的进程，活着


def _orphan_dirs(base: Path, live: set) -> List[Path]:
    """base 下以 uuid 命名、且 sid 不在 live 里的子目录。

    只认 uuid 名是硬约束：``projects/<slug>/`` 里还住着 ``memory/`` 这类非
    session 目录，按名字形状过滤才不会误伤。
    """
    try:
        return [
            d for d in sorted(base.iterdir())
            if d.is_dir() and is_uuid(d.name) and d.name not in live
        ]
    except OSError:
        return []


def gc_candidates(older_than: Optional[float] = None, note=print) -> List[GcItem]:
    """Claude Code 的回收候选。older_than 为 cutoff（unix 秒）时附带 B 档。"""
    home = claude_home()
    items: List[GcItem] = []
    try:
        live = _live_sessions(home)
    except RuntimeError as exc:
        note(f"warning: {exc}; skipping claude cleanup")
        return items
    if live is None:
        return items

    def add(category: str, path: Path, root: Path, check, tier: str = "A", after=None) -> None:
        """``root`` 是所属的存储目录；``check`` 在删除前再确认一次它仍然该删。"""
        items.append(GcItem(
            agent="claude", category=category, tier=tier, path=path, root=root,
            size=dir_size(path), after=after, check=check,
        ))

    gone = partial(partial, _session_gone, home)  # gone(sid) → 稍后再问这个会话还在不在

    # A：session-env/<sid>/ —— 每个 session 的环境快照，session 没了就是纯垃圾
    for directory in _orphan_dirs(home / "session-env", live):
        add("session-env 无主目录", directory, directory.parent, gone(directory.name))

    # A：uploads/<sid>/ —— session 上传的附件，session 没了就是纯垃圾
    for directory in _orphan_dirs(home / "uploads", live):
        add("uploads 无主目录", directory, directory.parent, gone(directory.name))

    # A：projects/<slug>/<sid>/ —— 子代理转录与 tool-results，判据是同级转录是否还在
    projects = home / "projects"
    for slug in sorted(projects.iterdir()):
        if not slug.is_dir():
            continue
        for directory in _orphan_dirs(slug, live):
            if not (slug / f"{directory.name}.jsonl").exists():
                add("projects 无主目录", directory, projects, gone(directory.name))
        # A：projects/<slug>/<sid>.desktop-released.json —— Desktop 删除留下的标记，
        # transcript 已不在就没有任何东西再引用它
        for marker in sorted(slug.glob(f"*{RELEASED_SUFFIX}")):
            sid = marker.name[: -len(RELEASED_SUFFIX)]
            if is_uuid(sid) and sid not in live and not (slug / f"{sid}.jsonl").exists():
                add("Desktop 释放标记失效", marker, projects, gone(sid))

    # A：sessions/<pid>.json（+ 同 pid 的 .key）—— 进程没了，元数据就是死的
    sessions_dir = home / "sessions"
    if sessions_dir.is_dir():
        for meta in sorted(sessions_dir.glob("*.json")):
            if not meta.stem.isdigit():
                continue
            try:
                record = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            # 文件名即 pid，再要求 JSON 里的 pid 自洽——看不懂的文件不动
            if not isinstance(record, dict) or record.get("pid") != int(meta.stem) or _pid_alive(int(meta.stem)):
                continue
            siblings = [p for p in sessions_dir.glob(f"{meta.stem}.*") if p != meta]

            def drop_siblings(_path, targets=siblings):
                for sibling in targets:
                    sibling.unlink(missing_ok=True)

            size = dir_size(meta) + sum(dir_size(p) for p in siblings)
            items.append(GcItem(
                agent="claude", category="sessions 元数据失效", path=meta,
                size=size, after=drop_siblings, root=sessions_dir,
                check=lambda pid=int(meta.stem): not _pid_alive(pid),
            ))

    # A：Desktop 面板条目 —— cliSessionId 指向的 CLI session 已不在
    _entries, orphan_entries = _orphan_panel_entries(live, note)
    if orphan_entries:
        if not os.environ.get("CLAUDE_DESKTOP_SESSIONS_DIR") and safety.app_running(DESKTOP_APP):
            note(
                f"warning: {DESKTOP_APP} Desktop is running; skipping "
                f"{len(orphan_entries)} orphan panel entr(ies)"
            )
        else:
            for sid, entry in orphan_entries:
                # 删文件还不够：Desktop 的内存态会写回，必须补墓碑（同 purge）
                add(
                    "Desktop 面板条目失效", entry, desktop_sessions_dir(),
                    partial(_panel_entry_orphaned, home, sid, entry), after=_tombstone,
                )

    # A：scratchpad <root>/<slug>/<sid>/ —— 尽力而为，缺目录就当没有
    owns_scratch = os.environ.get("CLAUDE_SCRATCHPAD_ROOT") or _shares_default_stores()
    scratch = scratchpad_root() if owns_scratch else None
    if scratch is not None and scratch.is_dir():
        for slug in sorted(scratch.iterdir()):
            if not slug.is_dir():
                continue
            for directory in _orphan_dirs(slug, live):
                add("scratchpad 无主目录", directory, scratch, gone(directory.name))

    if older_than is None:
        return items

    # B：按 mtime 裁的缓存目录（内容哈希 / 时间戳命名，不绑定 session）
    for name in _STALE_DIRS:
        base = home / name
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            try:
                if entry.stat().st_mtime >= older_than:
                    continue
            except OSError:
                continue
            add(f"{name} 过期", entry, base, partial(older, entry, older_than), tier="B")

    # B：file-history/<sid>/ 按 sid 组织，只裁非活 session 的
    for directory in _orphan_dirs(home / "file-history", live):
        try:
            if directory.stat().st_mtime >= older_than:
                continue
        except OSError:
            continue
        add(
            "file-history 过期", directory, directory.parent,
            lambda path=directory: older(path, older_than) and _session_gone(home, path.name), tier="B",
        )

    return items
