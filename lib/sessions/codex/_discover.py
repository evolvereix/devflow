"""Codex 会话发现、spawn 子代理关系、云端状态探测与归属判断。"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import (
    Dict,
    Iterable,
    List,
    Optional,
)


from ..model import (
    SessionInfo,
    children_map as _children_map,
    clip,
    expand_descendants as _expand_descendants,
    extract_text,
    is_uuid,
    looks_like_prose,
    read_tail_lines,
    root_ancestor as _root_ancestor,
)
from ..sqlite_util import (
    column_exists as _column_exists,
    connect_readonly_retry as _connect_ro,
    db_present as _db_present,
    placeholders as _placeholders,
    table_exists as _table_exists,
)

from ._common import (
    _CHATGPT_HOST_SQL,
    _catalog_dbs,
    _checked_rollout_cwd,
    _find_rollout,
    _global_settings_statements,
    _memory_dbs,
    _ro,
    _rollout_id,
    _rollout_metadata,
    _rollouts,
    _store_inside_home,
    codex_home,
    global_state_file,
)

def _catalog(home: Path, strict: bool = False) -> tuple:
    """Desktop 对话列表缓存：(thread_id → source_kind 集合, thread_id → display_title)。

    ``display_title`` 是 ChatGPT Desktop 侧栏显示的摘要名（Desktop 自己概括后写入），
    与真相源 ``threads.title``（首条提示词原文）是两套；list 的标题优先取前者。
    """
    kinds: dict = {}
    titles: dict = {}
    for db in _catalog_dbs(home):
        try:
            conn = _connect_ro(db)
            try:
                if not _table_exists(conn, "local_thread_catalog"):
                    if strict:
                        raise RuntimeError(f"cannot determine desktop visibility: {db}: local_thread_catalog missing")
                    continue
                for column in ("thread_id", "source_kind"):
                    if not _column_exists(conn, "local_thread_catalog", column):
                        if strict:
                            raise RuntimeError(
                                f"cannot determine desktop visibility: {db}: {column} missing"
                            )
                        # A stale/partial catalog schema cannot establish visibility.
                        # Ignore this cache in non-strict discovery instead of exposing
                        # sqlite3.Row's raw IndexError to `session list`.
                        break
                else:
                    has_title = _column_exists(conn, "local_thread_catalog", "display_title")
                    for row in conn.execute("SELECT * FROM local_thread_catalog"):
                        kinds.setdefault(row["thread_id"], set()).add(row["source_kind"])
                        title = row["display_title"] if has_title else None
                        if isinstance(title, str) and title and row["thread_id"] not in titles:
                            titles[row["thread_id"]] = title
            finally:
                conn.close()
        except sqlite3.Error as exc:
            if strict:
                raise RuntimeError(f"cannot determine desktop visibility: {db}: {exc}") from exc
            continue
    return kinds, titles


def _visibility(session_id: str, kinds: dict) -> str:
    entry = kinds.get(session_id)
    if not entry:
        return "local-only"           # Desktop 列表看不到
    if "chatgpt" in entry:
        return "cloud+local"          # 已同步 ChatGPT 云端
    return "desktop+local"            # Desktop 列表可见，但只是本地来源


def _rollout_tail(path: Optional[Path], limit: int) -> str:
    if path is None or not path.is_file():
        return ""
    best = ""
    for line in reversed(read_tail_lines(path)):
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        payload = record.get("payload") or {}
        if record.get("type") == "response_item" and payload.get("type") == "message":
            role = payload.get("role")
            if role in ("user", "assistant"):
                text = extract_text(payload.get("content"))
                if _looks_like_user_prompt(text) if role == "user" else looks_like_prose(text):
                    best = text
                    break
    return clip(best, limit)


def _session_profile(metadata) -> Optional[str]:
    for field in ("config_profile", "profile"):
        if field in metadata.keys():
            value = metadata[field]
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _parse_source_subagent(source) -> tuple:
    """解析 threads.source / session_meta.payload.source 中的 subagent 信息。

    返回 ``(is_subagent, parent_thread_id, {agent_nickname, agent_role, agent_path})``。
    attached_thread / forked_from_id 属于用户分支对话，不在此识别。
    """
    parsed = source
    if isinstance(source, str):
        stripped = source.strip()
        if stripped == "subagent":
            return True, None, {}
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return False, None, {}
        else:
            return False, None, {}
    if not isinstance(parsed, dict) or "subagent" not in parsed:
        return False, None, {}
    sub = parsed["subagent"]
    if isinstance(sub, dict):
        spawn = sub.get("thread_spawn")
        if isinstance(spawn, dict):
            parent = spawn.get("parent_thread_id")
            parent_id = parent if isinstance(parent, str) and is_uuid(parent) else None
            meta = {
                key: spawn.get(key)
                for key in ("agent_nickname", "agent_role", "agent_path")
                if isinstance(spawn.get(key), str) and spawn.get(key)
            }
            return True, parent_id, meta
    return True, None, {}


def _rollout_subagent_info(sid: str, metadata: dict) -> tuple:
    """从 rollout 首行 session_meta 提取 (is_subagent, parent_ids, label_meta)。"""
    is_sub, src_parent, meta = _parse_source_subagent(metadata.get("source"))
    if metadata.get("thread_source") == "subagent":
        is_sub = True
    parents = set()
    if src_parent and src_parent != sid:
        parents.add(src_parent)
    for key in ("parent_thread_id", "parent_session_id", "session_id"):
        val = metadata.get(key)
        if isinstance(val, str) and is_uuid(val) and val != sid:
            parents.add(val)
    if parents:
        is_sub = True
    for key in ("agent_nickname", "agent_role", "agent_path"):
        if key not in meta:
            val = metadata.get(key)
            if isinstance(val, str) and val:
                meta[key] = val
    return is_sub, parents, meta


def _subagent_label(meta: dict) -> str:
    """为没有标题的 Codex subagent 构造可读名称（昵称 / 角色 / 路径）。"""
    nickname = (meta.get("agent_nickname") or "").strip()
    role = (meta.get("agent_role") or "").strip()
    path = (meta.get("agent_path") or "").strip()
    head = nickname
    if role and role != nickname:
        head = f"{head} [{role}]" if head else f"[{role}]"
    if path:
        return f"{head} · {path}" if head else path
    return head


def _looks_like_user_prompt(text: str) -> bool:
    """过滤 XML 包装块及 Codex 自动注入的 AGENTS.md 指令头。"""
    if not looks_like_prose(text):
        return False
    return not text.lstrip().startswith("# AGENTS.md instructions")


def _read_spawn_edges(conn, parents: dict, nested: set) -> bool:
    """从 state_5.sqlite 的 thread_spawn_edges 表读取父子关系；返回表是否存在。"""
    if not _table_exists(conn, "thread_spawn_edges"):
        return False
    for row in conn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"):
        parent, child = row[0], row[1]
        if (
            isinstance(parent, str) and isinstance(child, str)
            and is_uuid(parent) and is_uuid(child) and parent != child
        ):
            parents.setdefault(child, set()).add(parent)
            nested.add(child)
    return True


def _spawn_graph(home: Path, *, strict: bool = False) -> tuple:
    """汇总本机 Codex 的父子派生关系，返回 ``(child -> {parent_ids}, nested_ids)``。

    优先读 ``state_5.sqlite`` 的 ``thread_spawn_edges`` 与 ``threads.source`` /
    ``thread_source``；对库里没有的 rollout、缺少这些列的旧库或缺失父边记录的子线程，
    再补读 rollout 首行 ``session_meta``。用户手动开的 ``attached_thread`` /
    ``forked_from_id`` 不计入派生关系。
    """
    parents: dict = {}
    nested: set = set()
    db_ids: set = set()
    has_edges = False
    has_source_cols = False
    state_db = home / "state_5.sqlite"
    if _db_present(state_db):
        try:
            conn = _connect_ro(state_db)
            try:
                has_edges = _read_spawn_edges(conn, parents, nested)
                if _table_exists(conn, "threads"):
                    cols = {r["name"] for r in conn.execute("PRAGMA table_info(threads)")}
                    want = [c for c in ("id", "source", "thread_source") if c in cols]
                    has_source_cols = "source" in cols or "thread_source" in cols
                    if "id" in want:
                        for row in conn.execute(f"SELECT {', '.join(want)} FROM threads"):
                            sid = row["id"]
                            if not isinstance(sid, str) or not is_uuid(sid):
                                continue
                            db_ids.add(sid)
                            if "thread_source" in cols and row["thread_source"] == "subagent":
                                nested.add(sid)
                            if "source" in cols:
                                is_sub, src_parent, _meta = _parse_source_subagent(row["source"])
                                if is_sub:
                                    nested.add(sid)
                                if src_parent and src_parent != sid:
                                    parents.setdefault(sid, set()).add(src_parent)
                                    nested.add(sid)
            finally:
                conn.close()
        except sqlite3.Error:
            if strict:
                raise

    seen_rollouts: set = set()
    for name in ("sessions", "archived_sessions"):
        base = home / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("rollout-*.jsonl"), key=lambda p: p.name, reverse=True):
            sid = _rollout_id(path)
            if sid is None or sid in seen_rollouts:
                continue
            seen_rollouts.add(sid)
            if sid in db_ids and has_edges and has_source_cols and (sid not in nested or sid in parents):
                continue
            meta = _rollout_metadata(path)
            if not meta:
                continue
            own = meta.get("id") or sid
            if own != sid:
                continue
            is_sub, rollout_parents, _sub_meta = _rollout_subagent_info(sid, meta)
            if is_sub:
                nested.add(sid)
            if rollout_parents:
                parents.setdefault(sid, set()).update(rollout_parents)
                nested.add(sid)
    return parents, nested


def expand_purge_ids(ids: Iterable[str]) -> Dict[str, List[str]]:
    """Return {requested_id: [subagent_descendant_ids...]} for purge --dry-run / confirm."""
    requested = [sid for sid in ids if is_uuid(sid)]
    if not requested:
        return {}
    parents, _nested = _spawn_graph(codex_home(), strict=False)
    children = _children_map(parents)
    return {sid: sorted(_expand_descendants(children, {sid}) - {sid}) for sid in requested}


def discover(
    preview_chars: int = 120,
    include_archived: bool = False,
    strict_catalog: bool = False,
    strict_state: bool = False,
    include_subagents: bool = False,
) -> List[SessionInfo]:
    home = codex_home()
    catalog_kinds, catalog_titles = _catalog(home, strict=strict_catalog)
    sessions: dict = {}
    parents: dict = {}
    nested: set = set()
    sub_metas: dict = {}
    db_ids: set = set()
    has_edges = False
    has_source_cols = False

    db = home / "state_5.sqlite"
    if _db_present(db):
        try:
            conn = _connect_ro(db)
            try:
                has_edges = _read_spawn_edges(conn, parents, nested)
                if _table_exists(conn, "threads"):
                    for row in conn.execute("SELECT * FROM threads"):
                        keys = row.keys()
                        sid = row["id"]
                        db_ids.add(sid)
                        archived = bool(row["archived"]) if "archived" in keys else False
                        provider = row["model_provider"] if "model_provider" in keys else ""
                        rollout = Path(row["rollout_path"]) if row["rollout_path"] else None
                        head = row["first_user_message"] if "first_user_message" in keys else ""
                        has_source_cols = has_source_cols or ("source" in keys or "thread_source" in keys)
                        meta_dict = {}
                        if "source" in keys:
                            is_sub, src_parent, meta_dict = _parse_source_subagent(row["source"])
                            if is_sub:
                                nested.add(sid)
                            if src_parent and src_parent != sid:
                                parents.setdefault(sid, set()).add(src_parent)
                                nested.add(sid)
                        if "thread_source" in keys and row["thread_source"] == "subagent":
                            nested.add(sid)
                        for col in ("agent_nickname", "agent_role", "agent_path"):
                            if col in keys and isinstance(row[col], str) and row[col]:
                                meta_dict.setdefault(col, row[col])
                        if meta_dict:
                            sub_metas[sid] = meta_dict
                        sessions[sid] = SessionInfo(
                            agent="codex",
                            session_id=sid,
                            updated_at=float(row["updated_at"]) if row["updated_at"] else None,
                            title=clip(row["title"] or "", preview_chars),
                            cwd=row["cwd"] or "",
                            visibility=_visibility(sid, catalog_kinds),
                            path=rollout,
                            head=clip(head or "", preview_chars),
                            archived=archived,
                            model_provider=provider or "",
                            profile=_session_profile(row),
                        )
            finally:
                conn.close()
        except sqlite3.Error:
            if strict_state:  # 批量删除按归档状态选目标，主库读不全就不能选
                raise

    # 索引里的名字补位 + 兜底：磁盘上有 rollout 但库里没有的 session
    index = home / "session_index.jsonl"
    if index.is_file():
        for line in index.read_text(encoding="utf-8", errors="replace").split("\n"):
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            sid = record.get("id")
            if sid in sessions and not sessions[sid].title:
                sessions[sid].title = clip(record.get("thread_name") or "", preview_chars)

    rollouts_by_id: dict = {}
    for name in ("sessions", "archived_sessions"):
        # 同一个 thread 的几段里，先遇到最新的一段；顺带建索引避免后面逐个 rglob
        base = home / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("rollout-*.jsonl"), key=lambda p: p.name, reverse=True):
            sid = _rollout_id(path)
            if sid is None:
                continue
            rollouts_by_id.setdefault(sid, path)
            if sid in sessions:
                continue
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                continue
            sessions[sid] = SessionInfo(
                agent="codex",
                session_id=sid,
                updated_at=mtime,
                visibility=_visibility(sid, catalog_kinds),
                path=path,
                archived=name == "archived_sessions",
            )

    # 先解析每个会话的 rollout 路径、基础体积和（必要时的）session_meta 派生关系
    own_sizes: dict = {}
    rollout_metas: dict = {}
    for sid, info in sessions.items():
        if info.path is None or not info.path.is_file():
            found = rollouts_by_id.get(sid)
            if found is not None:
                info.path = found
        if info.path is not None and info.path.is_file():
            try:
                own_sizes[sid] = info.path.stat().st_size
            except FileNotFoundError:
                continue
            need_lineage = (
                sid not in db_ids or not has_edges or not has_source_cols
                or (sid in nested and sid not in parents)
            )
            need_fields = (not info.archived or include_archived) and (
                info.profile is None or not info.cwd or not info.model_provider
            )
            if need_lineage or need_fields:
                metadata = _rollout_metadata(info.path)
                if metadata and (metadata.get("id") or metadata.get("session_id")) == sid:
                    rollout_metas[sid] = metadata
                    is_sub, rollout_parents, meta_dict = _rollout_subagent_info(sid, metadata)
                    if is_sub:
                        nested.add(sid)
                    if rollout_parents:
                        parents.setdefault(sid, set()).update(rollout_parents)
                        nested.add(sid)
                    if meta_dict:
                        sub_metas.setdefault(sid, {}).update(meta_dict)

    universe = set(sessions)
    children = _children_map({c: ps & universe for c, ps in parents.items() if c in universe})
    roots: dict = {}
    total_sizes: dict = {}
    for sid in sessions:
        root = _root_ancestor(sid, parents, universe)
        roots[sid] = root
        if sid in own_sizes:
            total_sizes[root] = total_sizes.get(root, 0) + own_sizes[sid]

    result = []
    for sid, info in sessions.items():
        known_parents = parents.get(sid, set())
        live_parents = sorted(known_parents & universe)
        is_folded = bool(live_parents)
        info.is_subagent = (sid in nested) or is_folded
        if info.is_subagent:
            info.parent_id = live_parents[0] if live_parents else (sorted(known_parents)[0] if known_parents else None)
        descendants = sorted(_expand_descendants(children, {sid}) - {sid})
        info.subagent_ids = descendants
        info.subagent_count = len(descendants)
        info.archived = info.archived or sessions[roots[sid]].archived

        if not include_subagents and is_folded:
            continue
        if info.archived and not include_archived:
            continue

        # 只展示一个名字，Desktop 侧栏的摘要名优先；真相源 title / 索引 thread_name / subagent 标签依次回退
        info.desktop_title = clip(catalog_titles.get(sid, ""), preview_chars)
        info.title = info.desktop_title or info.title
        if not info.title and info.is_subagent:
            label = _subagent_label(sub_metas.get(sid, {}))
            if label:
                info.title = clip(label, preview_chars)

        info.size_bytes = own_sizes.get(sid) if include_subagents else total_sizes.get(sid, own_sizes.get(sid))
        metadata = rollout_metas.get(sid)
        if metadata is None and info.path is not None and info.path.is_file():
            if info.profile is None or not info.cwd or not info.model_provider:
                candidate = _rollout_metadata(info.path)
                if candidate and (candidate.get("id") or candidate.get("session_id")) == sid:
                    metadata = candidate
        if metadata:
            info.profile = info.profile or _session_profile(metadata)
            if not info.model_provider and isinstance(metadata.get("model_provider"), str):
                info.model_provider = metadata["model_provider"]
            if not info.cwd and isinstance(metadata.get("cwd"), str):
                info.cwd = metadata["cwd"]
        if not info.cwd and info.is_subagent and info.parent_id in sessions:
            info.cwd = sessions[info.parent_id].cwd
        info.tail = _rollout_tail(info.path, preview_chars)
        if not info.head and info.path is not None and info.path.is_file():
            with info.path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        record = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    payload = record.get("payload") or {}
                    if (
                        record.get("type") == "response_item"
                        and payload.get("type") == "message"
                        and payload.get("role") == "user"
                    ):
                        text = extract_text(payload.get("content"))
                        if _looks_like_user_prompt(text):
                            info.head = clip(text, preview_chars)
                            break
        result.append(info)
    return result


def owns_session(session_id: str) -> bool:
    """purge 的 agent 归属探测：id 是否属于本机 Codex。"""
    home = codex_home()
    db = home / "state_5.sqlite"
    if db.is_file():
        try:
            conn = _connect_ro(db)
            try:
                if _table_exists(conn, "threads"):
                    row = conn.execute(
                        "SELECT count(*) FROM threads WHERE id=?", (session_id,)
                    ).fetchone()
                    if row[0]:
                        return True
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return _find_rollout(home, session_id) is not None or _has_local_residue(home, session_id)


def _has_local_residue(home: Path, session_id: str) -> bool:
    """threads 行与 rollout 都没了、但本机仍留着这条 thread 的衍生物——典型是
    原生 ``codex delete`` 之后：它只清 CLI 核心存储，history / global-state /
    Desktop 列表缓存都还在（2026-09-24 实测）。这时 id 仍归 codex，purge 负责
    收尾。只认「整值等于 id」的结构化命中，不做子串匹配：别家 session 的 id
    被贴进 codex 的 prompt 文本里，不该让它被判成 codex 的。云端对话
    （``source_kind='chatgpt'``）整条排除——它的 id 同样会出现在 global-state
    里，但那该走 is_cloud_chat 的指引，不能被 purge 接手。"""
    if is_cloud_chat(session_id):
        return False
    return (
        _history_mentions(home / "history.jsonl", session_id)
        or _global_state_mentions(global_state_file(), session_id)
        or any(_catalog_has_local_row(db, session_id) for db in _catalog_dbs(home))
        or bool(_auxiliary_thread_ids(home, [session_id])[0])
    )


def _auxiliary_thread_ids(home: Path, ids: List[str]) -> tuple:
    """仅用附属表的归属列判断目标残留；正文提及不算归属，不可读单独报告。"""
    remaining = set()
    unreadable = set()
    settings = home / ".codex-global-state.sqlite"
    if _db_present(settings):
        try:
            conn = _connect_ro(settings)
            try:
                _global_settings_statements(conn, ids, remaining)
            finally:
                conn.close()
        except (sqlite3.Error, RuntimeError):
            unreadable.add(settings)
    stores = [(home / "state_5.sqlite", "thread_read_receipts")]
    stores.extend((db, "stage1_outputs") for db in _memory_dbs(home))
    for db, table in stores:
        if not _db_present(db):
            continue
        try:
            conn = _connect_ro(db)
            try:
                if _table_exists(conn, table):
                    remaining.update(row[0] for row in conn.execute(
                        f"SELECT DISTINCT thread_id FROM {table} "
                        f"WHERE thread_id IN ({_placeholders(ids)})", ids,
                    ))
                if (
                    table == "stage1_outputs"
                    and _column_exists(conn, "jobs", "kind")
                    and _column_exists(conn, "jobs", "job_key")
                ):
                    remaining.update(row[0] for row in conn.execute(
                        "SELECT job_key FROM jobs WHERE kind='memory_stage1' "
                        f"AND job_key IN ({_placeholders(ids)})", ids,
                    ))
            finally:
                conn.close()
        except sqlite3.Error:
            unreadable.add(db)
    return remaining, unreadable


def _history_mentions(path: Path, session_id: str) -> bool:
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return False
    for line in lines:
        if session_id not in line:
            continue
        try:
            if json.loads(line).get("session_id") == session_id:
                return True
        except (ValueError, AttributeError):
            continue
    return False


def _global_state_mentions(path: Path, session_id: str) -> bool:
    """键名或某个字符串值恰为 id（如 ``unread-thread-ids-by-host-v1`` 列表项）。"""
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if session_id in node:
                return True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
        elif node == session_id:
            return True
    return False


def _catalog_has_local_row(db: Path, session_id: str) -> bool:
    if not db.is_file():
        return False
    try:
        conn = _connect_ro(db)
        try:
            if not _column_exists(conn, "local_thread_catalog", "source_kind"):
                return False
            row = conn.execute(
                "SELECT count(*) FROM local_thread_catalog "
                "WHERE thread_id=? AND coalesce(source_kind, '') != 'chatgpt'",
                (session_id,),
            ).fetchone()
            return bool(row[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def is_cloud_chat(session_id: str) -> bool:
    """id 是否是一条 ChatGPT 云端对话（chat）——只读判断，供 purge 给指引。

    数据源是 Desktop 落在本地的对话列表缓存（``sqlite/codex.db`` 或旧版
    ``sqlite/codex-dev.db`` 的
    ``local_thread_catalog``，``source_kind='chatgpt'``）。这类对话正文在云端，
    删本地缓存行下次同步就回来，**不能** purge；purge 据此报错并指引去 App 删。
    库/表缺失一律返回 False（当作「不是云端对话」，走原本的 not found 报错）。
    """
    for db in _catalog_dbs(codex_home()):
        try:
            conn = _connect_ro(db)
            try:
                if not _column_exists(conn, "local_thread_catalog", "source_kind"):
                    continue
                row = conn.execute(
                    "SELECT count(*) FROM local_thread_catalog "
                    "WHERE thread_id=? AND source_kind='chatgpt'",
                    (session_id,),
                ).fetchone()
                if row[0]:
                    return True
            finally:
                conn.close()
        except sqlite3.Error:
            continue
    return False


_UNKNOWN_THREADS = "cannot tell which codex threads still exist (state_5.sqlite missing or unreadable)"


def _live_thread_state(
    home: Path, want_cwds: bool = False, heads: Optional[dict] = None, allow_empty: bool = False
) -> Optional[tuple]:
    """活 thread 的 ``(id 集合, id → cwd 集合, 问不出 cwd 的 id 集合)``。

    活 thread = ``state_5.sqlite`` 的 threads 行 ∪ 磁盘上的 rollout id：discover
    会把「库里没有行但磁盘有 rollout」的 session 也列出来，所以 rollout 同样算活口。
    state_5 存在却读不出、或 rollout 目录列不全时返回 None：宁可整轮跳过，也不能把
    「读不到」误当成「一个 thread 都不活」而清空所有从属表 / 删掉别人的工作目录。

    state_5 不存在、磁盘上也没有任何 rollout 时同样返回 None：分不清是真的没有
    thread，还是真相源被移走了。``allow_empty`` 给 purge 用：最后一个会话可能刚被它
    自己删掉。

    ``want_cwds`` 为假时不去逐个读 rollout 首行（cwd 只有「无项目工作目录」这条
    规则要用，没用上就不付这份 IO），后两项为空。``heads`` 缓存读到过的 cwd，供删除
    前反复核对时使用。
    """
    ids = set()
    cwds: Dict[str, set] = {}
    db = home / "state_5.sqlite"
    has_db = _db_present(db)
    if has_db:
        conn = _ro(db)
        if conn is None:
            return None
        try:
            if not _table_exists(conn, "threads"):
                return None
            for row in conn.execute("SELECT id, cwd FROM threads"):
                ids.add(row["id"])
                if row["cwd"]:
                    cwds.setdefault(row["id"], set()).add(row["cwd"])
        except sqlite3.Error:
            return None
        finally:
            conn.close()
    try:
        rollouts = _rollouts(home)
    except OSError:
        return None
    heads = {} if heads is None else heads
    for path in rollouts:
        owner = _rollout_id(path) or str(path)
        if owner != str(path):
            ids.add(owner)
        if want_cwds and path.suffix == ".jsonl":  # 压缩过的读不了，cwd 只能看库
            try:
                cwd = _checked_rollout_cwd(path, heads)
            except OSError:
                return None  # 扫描中移走、改写或无法核实的文件可能属于候选目录
            if cwd:
                cwds.setdefault(owner, set()).add(cwd)
    if not ids and not has_db and not allow_empty:
        return None
    if not want_cwds:
        return ids, {}, set()
    return ids, cwds, ids - cwds.keys()


def _path_and_parents(raw: str) -> set:
    """路径本身与全部上级目录的绝对路径，按字面和解析符号链接后的写法各算一份。

    thread 的 cwd 可以是工作目录里的子目录：判断「目录还有没有人用」必须看它是不是
    某个 cwd 的上级，只比较两个字符串是否相等会漏。
    """
    path = Path(os.path.normpath(raw))
    forms = {path, *path.parents}
    try:
        resolved = path.resolve()
        forms.update((resolved, *resolved.parents))
    except (OSError, RuntimeError):
        pass
    return {str(form) for form in forms}


def _cloud_list_complete(home: Path) -> bool:
    """Desktop 缓存的云端对话列表是否完整到能判断「这个 id 不是云端对话」。

    新旧版本的目录库可能并存，也可能属于不同账号，所以每个库的 ChatGPT 列表都必须已
    完成首次同步。没有目录库、正在重新同步（如刚跑过 ``session refresh``）或读不出
    都不算。
    """
    return _cloud_list_status(home)[0] == "complete"


def _cloud_list_status(home: Path) -> tuple:
    """返回 ``(none|complete|unknown, 已读到的云端 id)``。"""
    dbs = _catalog_dbs(home)
    if not dbs:
        return "none", set()
    ids = set()
    has_cloud_list = False
    for db in dbs:
        if not _store_inside_home(db, home):
            return "unknown", set()
        try:
            conn = _connect_ro(db)
            try:
                required = ("local_thread_catalog", "local_thread_catalog_sync_state")
                if any(not _table_exists(conn, table) for table in required):
                    return "unknown", set()
                if any(not _column_exists(conn, "local_thread_catalog", column)
                       for column in ("thread_id", "source_kind")):
                    return "unknown", set()
                if not _column_exists(conn, "local_thread_catalog_sync_state", "host_id") \
                        or not _column_exists(conn, "local_thread_catalog_sync_state", "initial_build_complete"):
                    return "unknown", set()
                cloud_rows = conn.execute(
                    "SELECT thread_id FROM local_thread_catalog WHERE source_kind='chatgpt'"
                ).fetchall()
                sync_rows = conn.execute(
                    "SELECT initial_build_complete FROM local_thread_catalog_sync_state "
                    f"WHERE {_CHATGPT_HOST_SQL}"
                ).fetchall()
                ids.update(row[0] for row in cloud_rows if row[0])
                if sync_rows:
                    if not all(row[0] for row in sync_rows):
                        return "unknown", set()
                    has_cloud_list = True
                    continue
                if cloud_rows:
                    return "unknown", set()
                if not _table_exists(conn, "local_thread_catalog_hosts"):
                    return "unknown", set()
                if not _column_exists(conn, "local_thread_catalog_hosts", "host_kind"):
                    return "unknown", set()
                host_rows = conn.execute(
                    "SELECT count(*) FROM local_thread_catalog_hosts WHERE host_kind='chatgpt'"
                ).fetchone()[0]
                if host_rows:
                    return "unknown", set()
            finally:
                conn.close()
        except sqlite3.Error:
            return "unknown", set()
    return ("complete" if has_cloud_list else "none"), ids
