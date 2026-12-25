"""Codex 会话彻底删除（`session purge`）与 ChatGPT 列表缓存刷新（`session refresh`）。"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from typing import (
    List,
    Optional,
)


from .. import safety
from ..model import (
    children_map as _children_map,
    expand_descendants as _expand_descendants,
    jsonl_mentions,
    remove_tree,
    rewrite_file,
    rewrite_jsonl as _rewrite_jsonl,
)
from ..sqlite_util import (
    UNREADABLE,
    any_of as _any_of,
    column_exists as _column_exists,
    count as _count,
    count_thread_rows as _count_thread_rows,
    placeholders as _placeholders,
    table_exists as _table_exists,
)

from ._common import (
    APP_NAME,
    _CHATGPT_HOST_SQL,
    _apply_with,
    _catalog_count,
    _catalog_dbs,
    _db_backups,
    _global_settings_statements,
    _global_state_files,
    _memory_dbs,
    _parse_global_state,
    _prune_empty_parents,
    _read_global_state,
    _refuse_broken_stores,
    _ro,
    _rollout_id,
    _state_scrubber,
    _without_removed,
    codex_home,
    desktop_logs_dir,
)
from ._discover import (
    _auxiliary_thread_ids,
    _spawn_graph,
)
from ._workdirs import (
    _drop_projectless_workdirs,
    _note_kept_workdir,
    _projectless_workdirs_for,
    _workdir_sharers,
)

def _state_statements(conn, ids):
    ph = _placeholders(ids)
    steps = []
    if _table_exists(conn, "thread_artifacts"):
        steps.append((f"DELETE FROM thread_artifacts WHERE thread_id IN ({ph})", ids))
    if _table_exists(conn, "thread_dynamic_tools"):
        steps.append((f"DELETE FROM thread_dynamic_tools WHERE thread_id IN ({ph})", ids))
    if _table_exists(conn, "thread_read_receipts"):
        steps.append((f"DELETE FROM thread_read_receipts WHERE thread_id IN ({ph})", ids))
    if _table_exists(conn, "thread_spawn_edges"):
        steps.append((
            f"DELETE FROM thread_spawn_edges WHERE parent_thread_id IN ({ph}) "
            f"OR child_thread_id IN ({ph})",
            ids + ids,
        ))
    if _table_exists(conn, "threads"):
        steps.append((f"DELETE FROM threads WHERE id IN ({ph})", ids))
    return steps


def _catalog_statements(conn, ids, resync: bool):
    ph = _placeholders(ids)
    steps = []
    if _table_exists(conn, "thread_timeline_ledger"):
        steps.append((f"DELETE FROM thread_timeline_ledger WHERE thread_id IN ({ph})", ids))
    if _table_exists(conn, "automation_runs"):
        steps.append((f"DELETE FROM automation_runs WHERE thread_id IN ({ph})", ids))
    if _table_exists(conn, "inbox_items"):
        steps.append((f"DELETE FROM inbox_items WHERE thread_id IN ({ph})", ids))
    if _column_exists(conn, "automations", "target_thread_id"):
        steps.append((
            f"UPDATE automations SET target_thread_id=NULL WHERE target_thread_id IN ({ph})",
            ids,
        ))
    if _table_exists(conn, "local_thread_catalog"):
        steps.append((f"DELETE FROM local_thread_catalog WHERE thread_id IN ({ph})", ids))
    if resync:
        if _table_exists(conn, "thread_timeline_ledger"):
            steps.append((f"DELETE FROM thread_timeline_ledger WHERE {_CHATGPT_HOST_SQL}", ()))
        if _table_exists(conn, "local_thread_catalog"):
            steps.append(("DELETE FROM local_thread_catalog WHERE source_kind='chatgpt'", ()))
        if _table_exists(conn, "local_thread_catalog_sync_state"):
            steps.append((f"DELETE FROM local_thread_catalog_sync_state WHERE {_CHATGPT_HOST_SQL}", ()))
    if _table_exists(conn, "local_thread_catalog_metadata"):
        steps.append((
            "UPDATE local_thread_catalog_metadata SET catalog_revision=catalog_revision+1 WHERE id=1",
            (),
        ))
    return steps


def _session_named_paths(home: Path, ids: List[str]) -> List[Path]:
    """一遍目录扫描匹配全部 thread id；后台清理掉的临时目录可跳过。"""
    if not ids:
        return []
    pattern = re.compile("|".join(re.escape(sid) for sid in ids))

    def scan_error(exc):
        if not isinstance(exc, FileNotFoundError):
            raise RuntimeError(f"cannot scan Codex session files: {exc}") from exc

    paths = []
    for directory, dirs, files in os.walk(home, onerror=scan_error):
        for path in (Path(directory) / name for name in dirs + files if pattern.search(name)):
            # 段 id 恰好等于目标的 rollout 是别的 thread 的一段
            if _rollout_id(path) in (None, *ids):
                paths.append(path)
    return paths


def purge(
    ids: List[str],
    force: bool = False,
    terminate_holders: bool = False,
    note=print,
) -> int:
    """彻底删除 Codex thread（及其派生的 subagent）；返回退出码（0 干净 / 2 有残留字面量）。

    直接执行删除。ChatGPT 运行中默认拒绝；force=True 时走
    quit → 清理 → reopen（异常也保证 reopen）。
    """
    home = codex_home()
    logs_dir = desktop_logs_dir()
    state_db = home / "state_5.sqlite"
    catalog_dbs = _catalog_dbs(home)
    thread_stores = [
        state_db, *catalog_dbs, home / ".codex-global-state.sqlite",
        home / "thread_history_1.sqlite", home / "goals_1.sqlite",
        *_memory_dbs(home), home / "sqlite" / "codex-thread-summaries-dev.db",
    ]
    side_stores = [home / "queue_1.sqlite", home / "logs_2.sqlite"]
    _refuse_broken_stores([
        *thread_stores, *side_stores, *_db_backups(state_db), *_catalog_dbs(home, include_backups=True)
    ])

    is_real_home = home == Path.home() / ".codex"
    app_running = is_real_home and safety.app_running(APP_NAME)
    if app_running and not force:
        raise RuntimeError(f"{APP_NAME} is running; close it first or add --force")

    requested = list(dict.fromkeys(ids))
    # 级联展开主会话派生的全部 subagent；若即将退出 ChatGPT，退出后再复查一次
    parents, _nested = _spawn_graph(home, strict=not app_running)
    extra_subagents = sorted(_expand_descendants(_children_map(parents), requested) - set(requested))
    ids = requested + extra_subagents
    ph = _placeholders(ids)

    # 坏文件、正被别人写着的文件，要在退出 App、删除任何东西之前报错
    for name, field in (("history.jsonl", "session_id"), ("session_index.jsonl", "id")):
        if jsonl_mentions(home / name, field, ids):
            safety.refuse_other_writers(home / name)
    for path in _global_state_files(home, include_backups=True):
        _parse_global_state(_read_global_state(path), path)

    # 「无项目对话」的工作目录必须**在删库之前**读出来：cwd 只存在于 threads 行
    # 与 rollout 首行，两者删完就再也问不出这个对话的产出放在哪了
    workdirs = _projectless_workdirs_for(home, ids)
    # 子线程（sub-agent、审批评估……）的 cwd 继承父对话的目录：删掉一个子线程
    # 不等于目录没主人了，还被别的活 thread 当 cwd 的目录留下
    sharers, unknown_users = {}, ""
    try:
        sharers = _workdir_sharers(home, workdirs, ids)
    except RuntimeError as exc:
        unknown_users = str(exc)

    try:
        target_files = sorted(
            p for p in _session_named_paths(home, ids) if not p.is_symlink() and p.is_file()
        )
    except OSError as exc:
        raise RuntimeError(f"cannot inspect Codex session files: {exc}") from exc
    holders = safety.find_holders(target_files)
    # thread 库被后台 codex app-server 打开时（ChatGPT 之外的宿主也会起一个），
    # 它的内存态可能在我们删行后写回——不阻断，但要让人看见。
    # 只握着 logs / queue 库的 app-server 从不碰 thread 行，单独说明、不当警告
    db_holders = [pid for pid in safety.find_holders(thread_stores) if pid != os.getpid()]
    side_holders = [
        pid for pid in safety.find_holders(side_stores)
        if pid != os.getpid() and pid not in db_holders
    ]

    sub_suffix = f" (including {len(extra_subagents)} subagent(s))" if extra_subagents else ""
    note(
        f"targets: {len(ids)} thread(s){sub_suffix} · {len(target_files)} file(s) named after them"
        f" · {len(holders)} held open by another process"
    )
    for workdir in workdirs:
        if unknown_users or workdir in sharers:
            _note_kept_workdir(workdir, sharers.get(workdir), unknown_users, note)
        else:
            note(f"projectless_dir={workdir}")
    unsettled = workdirs if unknown_users else []  # 问不出还有没有人用，留着没删
    workdirs = [] if unknown_users else [w for w in workdirs if w not in sharers]
    for pid in holders:
        note(f"holder pid={pid} command={safety.describe_pid(pid)}")
    for pid in db_holders:
        parent = safety.parent_app(pid)
        note(
            f"warning: codex thread stores are open by pid={pid}"
            + (f" (spawned by {parent})" if parent else "")
            + f" command={safety.describe_pid(pid)}"
        )
    if db_holders:
        note(
            "  → cleanup proceeds; that process is not ChatGPT, but it may hold stale"
            " rows in memory and write them back — check `devflow-cli session list` afterwards"
        )
    for pid in side_holders:
        parent = safety.parent_app(pid)
        note(
            f"note: pid={pid}" + (f" (spawned by {parent})" if parent else "")
            + " holds only the logs/queue stores, not the thread stores — harmless, ignored"
        )
    before_state = _count(state_db, f"SELECT count(*) FROM threads WHERE id IN ({ph})", ids)
    note("desktop catalog stores: " + (", ".join(str(db) for db in catalog_dbs) or "none found"))
    before_catalog = _catalog_count(
        catalog_dbs, f"SELECT count(*) FROM local_thread_catalog WHERE thread_id IN ({ph})", ids
    )
    note(f"before: thread rows={before_state} · desktop catalog rows={before_catalog}")
    if UNREADABLE in (before_state, before_catalog):
        note(
            "  → a store could not be read even after retries (a background codex"
            " app-server is probably re-initialising it); cleanup still runs and the"
            " verification below is what counts"
        )

    if holders:
        if not terminate_holders:
            raise RuntimeError(
                "target is open; close the owning app/session or add --terminate-holders"
            )
        for pid in holders:
            if safety.is_ancestor_pid(pid):
                raise RuntimeError(
                    f"refusing to terminate ancestor PID {pid}; run from another terminal"
                )

    # 退出的 App 登记在 stack 上：离开 with 时（含抛错）重新打开
    with ExitStack() as stack:
        quit_app = is_real_home and safety.quit_apps({APP_NAME}, force, "--force", stack, note, set())
        if quit_app:
            # App 退出时可能刷出新的派生关系，退出后重新展开一次
            parents2, _ = _spawn_graph(home, strict=True)
            new_subs = sorted(_expand_descendants(_children_map(parents2), requested) - set(ids))
            if new_subs:
                for name, field in (("history.jsonl", "session_id"), ("session_index.jsonl", "id")):
                    if jsonl_mentions(home / name, field, new_subs):
                        safety.refuse_other_writers(home / name)
                new_files = sorted(
                    p for p in _session_named_paths(home, new_subs) if not p.is_symlink() and p.is_file()
                )
                new_holders = safety.find_holders(new_files)
                if new_holders:
                    if not terminate_holders:
                        raise RuntimeError(
                            "target is open; close the owning app/session or add --terminate-holders"
                        )
                    for pid in new_holders:
                        if safety.is_ancestor_pid(pid):
                            raise RuntimeError(
                                f"refusing to terminate ancestor PID {pid}; run from another terminal"
                            )
                    holders = sorted(set(holders) | set(new_holders))
                ids = ids + new_subs
                ph = _placeholders(ids)
                target_files = sorted(set(target_files) | set(new_files))
                note(f"subagents: +{len(new_subs)} additional spawned thread(s) flushed on {APP_NAME} quit")
            if new_subs or unsettled:
                # 补齐新子线程解除共享、或 App 退出前因库被锁未能确认的无项目目录
                all_workdirs = _projectless_workdirs_for(home, ids)
                try:
                    sharers2 = _workdir_sharers(home, all_workdirs, ids)
                except RuntimeError:
                    sharers2 = None
                if sharers2 is not None:
                    unsettled = []
                    workdirs = [w for w in all_workdirs if w not in sharers2]

        if holders:
            safety.terminate_pids(holders, note)

        _official_delete(state_db, ids, note)

        _apply_with(state_db, lambda c: _state_statements(c, ids), foreign_keys=True)

        history_db = home / "thread_history_1.sqlite"

        def build_history(conn):
            steps = []
            for table in (
                "thread_realtime_items",
                "thread_items",
                "thread_turns",
                "thread_history_projection_state",
            ):
                if _table_exists(conn, table):
                    steps.append((f"DELETE FROM {table} WHERE thread_id IN ({ph})", ids))
            return steps

        _apply_with(history_db, build_history)

        def build_goals(conn):
            steps = []
            for table in ("thread_goal_continuation_deferrals", "thread_goals"):
                if _table_exists(conn, table):
                    steps.append((f"DELETE FROM {table} WHERE thread_id IN ({ph})", ids))
            return steps

        _apply_with(home / "goals_1.sqlite", build_goals, foreign_keys=True)

        def build_queue(conn):
            steps = []
            for table in ("queued_items", "queued_thread_revisions"):
                if _table_exists(conn, table):
                    steps.append((f"DELETE FROM {table} WHERE thread_id IN ({ph})", ids))
            return steps

        _apply_with(home / "queue_1.sqlite", build_queue)

        like_params = [f"%{sid}%" for sid in ids]

        def build_memories(conn):
            steps = []
            if _table_exists(conn, "stage1_outputs"):
                # 其他会话的记忆可能提及目标 ID；只能按归属列删除本体记录。
                steps.append((
                    f"DELETE FROM stage1_outputs WHERE thread_id IN ({ph})", ids,
                ))
            # stage1 的 job_key 是所属线程；全局整理任务则保留，仅清执行者引用。
            if _column_exists(conn, "jobs", "kind") and _column_exists(conn, "jobs", "job_key"):
                steps.append((
                    "DELETE FROM jobs WHERE kind='memory_stage1' "
                    f"AND job_key IN ({ph})", ids,
                ))
            if _table_exists(conn, "jobs") and _column_exists(conn, "jobs", "worker_id"):
                steps.append((
                    f"UPDATE jobs SET worker_id=NULL WHERE worker_id IN ({ph})", ids
                ))
            return steps

        for memory_db in _memory_dbs(home):
            _apply_with(memory_db, build_memories)

        def build_logs(conn):
            if not _table_exists(conn, "logs"):
                return []
            clauses = _any_of("COALESCE(feedback_log_body,'') LIKE ?", len(ids))
            return [(
                f"DELETE FROM logs WHERE thread_id IN ({ph}) OR {clauses}",
                ids + like_params,
            )]

        _apply_with(home / "logs_2.sqlite", build_logs)

        for catalog_db in _catalog_dbs(home, include_backups=True):
            _apply_with(catalog_db, lambda c: _catalog_statements(c, ids, resync=False))

        def build_summaries(conn):
            if not _table_exists(conn, "thread_turn_summaries"):
                return []
            return [(f"DELETE FROM thread_turn_summaries WHERE thread_id IN ({ph})", ids)]

        _apply_with(home / "sqlite" / "codex-thread-summaries-dev.db", build_summaries)

        for backup in _db_backups(state_db):
            _apply_with(backup, lambda c: _state_statements(c, ids), foreign_keys=True)
        _rewrite_jsonl(home / "history.jsonl", "session_id", ids)
        _rewrite_jsonl(home / "session_index.jsonl", "id", ids)

        _scrub_global_state(home, ids)
        if logs_dir is not None:
            _scrub_desktop_logs(logs_dir, ids)
        # global-state 里的两个 projectless 键以 thread id 为键 / 元素，已被上面的
        # 全树剔除带走；这里补的是不含 id 的两样：工作目录本体与它的 trust 条目
        kept_dirs = unsettled + _drop_projectless_workdirs(home, workdirs, ids, note)

        # 官方 delete 和前面的清理可能改变目录内容，所以删除前重新扫描一遍。
        for path in sorted(_session_named_paths(home, ids), reverse=True):
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink(missing_ok=True)
                elif path.is_dir():
                    remove_tree(path, home)
                else:
                    continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise RuntimeError(f"cannot remove Codex session path {path}: {exc}") from exc
            # 删空的日期骨架（visualizations/YYYY/MM/DD、sessions/YYYY/MM/DD）
            # 一并收走，止步于 home 下的顶层目录本身
            _prune_empty_parents(path, home / path.relative_to(home).parts[0])

    # 数量和确切 ID 来自同一次 SQL 查询，不能依赖原始文件扫描找到 WAL 中的 ID。
    remaining_ids = set()
    after = {
        "thread rows": _count_thread_rows(state_db, "threads", "id", ids, remaining_ids),
        "history items": _count_thread_rows(
            home / "thread_history_1.sqlite", "thread_items", "thread_id", ids, remaining_ids,
        ),
    }
    catalog_counts = [
        _count_thread_rows(db, "local_thread_catalog", "thread_id", ids, remaining_ids)
        for db in _catalog_dbs(home)
    ]
    after["desktop catalog rows"] = (
        UNREADABLE if UNREADABLE in catalog_counts else str(sum(int(n) for n in catalog_counts))
    )
    note("after:  " + " · ".join(f"{k}={v}" for k, v in after.items()))
    rows_left = any(v not in ("0", UNREADABLE) for v in after.values())
    unreadable = any(v == UNREADABLE for v in after.values())

    auxiliary_ids, unreadable_stores = _auxiliary_thread_ids(home, ids)
    remaining_ids.update(auxiliary_ids)
    note(f"after auxiliary: remaining threads={len(auxiliary_ids)}"
         + (f" · unreadable stores={len(unreadable_stores)}" if unreadable_stores else ""))

    residual = safety.residual_scan(
        ids, [p for p in (home, logs_dir) if p is not None], unreadable_stores,
    )
    own_left = False
    children: List[str] = []
    forks: List[str] = []
    if residual:
        own_left = safety.report_residual(
            note, residual, ids, own_files=target_files,
            classify=lambda path: _classify_rollout(path, ids, children, remaining_ids, forks),
            own_ids=remaining_ids, unreadable=unreadable_stores,
        )
        if children:
            note(
                "  hint: the child thread(s) above were spawned by the purged thread and keep"
                " its id in their own metadata; to erase those mentions too:"
                f" devflow-cli session purge {' '.join(children)}"
            )
        if forks:
            note(
                "  hint: the attached/forked thread(s) above were kept intact; to remove them too:"
                f" devflow-cli session purge {' '.join(sorted(set(forks)))}"
            )
    unreadable = unreadable or bool(unreadable_stores)
    safety.report_unreadable(note, unreadable_stores)
    if rows_left or own_left or remaining_ids:
        affected = (
            f"{'at least ' if unreadable else ''}{len(remaining_ids)} of {len(ids)} thread(s)"
            if remaining_ids else "target records (affected IDs could not be resolved)"
        )
        note(
            f"result: INCOMPLETE — {affected} still have rows or files of their own"
            " in the local codex stores"
            + ("; remaining ids: " + ", ".join(sorted(remaining_ids)) if remaining_ids else "")
            + ("; a background codex app-server may have written them back — quit it and rerun"
               if db_holders else "; inspect the marked stores against desktop catalog stores above")
        )
        return 2
    if kept_dirs:
        note(
            f"result: INCOMPLETE — {len(ids)} thread(s) removed from the local codex stores, but"
            f" {len(kept_dirs)} projectless dir(s) were not removed (reasons listed above);"
            " fix the cause, then run devflow-cli session gc --agent codex"
        )
        return 2
    if unreadable:
        note(
            f"result: UNVERIFIED — cleanup ran for {len(ids)} thread(s) but a store or file could"
            " not be re-read; inspect the unreadable paths and rerun purge to confirm"
        )
        return 2
    if residual:
        note(
            f"result: OK — {len(ids)} thread(s) removed from the local codex stores;"
            f" {len(residual)} other file(s) still mention the id (listed above, exit 2)"
        )
        return 2
    note(
        f"result: OK — {len(ids)} thread(s) removed from the local codex stores;"
        " no local file mentions the id any more"
    )
    return 0


def _classify_rollout(path: Path, ids: List[str], children: List[str], own_ids=None, forks=None):
    """rollout 首行是 session_meta 时区分自身残留、派生子线程与分支对话。"""
    if path.suffix != ".jsonl":
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            first = json.loads(fh.readline() or "null")
    except (OSError, ValueError):
        return None
    if not isinstance(first, dict) or first.get("type") != "session_meta":
        return None
    payload = first.get("payload") or {}
    own_id = str(payload.get("id") or "")
    if own_id in ids:
        if own_ids is not None:
            own_ids.add(own_id)
        return True, "the thread's own rollout still exists — cleanup incomplete"
    parents = {
        str(payload.get(key) or "")
        for key in ("session_id", "parent_thread_id", "parent_session_id")
    }
    if own_id and parents & set(ids):
        children.append(own_id)
        return False, f"child thread {own_id} spawned by the purged thread (mentions it as its parent)"
    forked_from = str(payload.get("forked_from_id") or "")
    if own_id and forked_from in ids:
        if forks is not None:
            forks.append(own_id)
        return False, f"attached/forked thread {own_id} keeps source id in forked_from_id"
    return None


def _spawned_threads(state_db: Path, session_id: str) -> Optional[set]:
    """``session_id`` 派生出的全部子孙 thread；关系读不出来返回 None。"""
    conn = _ro(state_db) if state_db.is_file() else None
    if conn is None:
        return None
    try:
        if not _table_exists(conn, "thread_spawn_edges"):
            return set()
        return {row[0] for row in conn.execute(
            "WITH RECURSIVE spawned(id) AS ("
            "SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? "
            "UNION SELECT child_thread_id FROM thread_spawn_edges JOIN spawned ON parent_thread_id=spawned.id"
            ") SELECT id FROM spawned", (session_id,),
        )} - {session_id}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _official_delete(state_db: Path, ids: List[str], note) -> None:
    """先让 Codex 自己删一遍；后面的逐项清理不依赖它。

    ``codex delete`` 会连带删掉这个 thread 的全部子孙（含归档的）。子孙不全在 ``ids`` 里，
    或者问不出有没有子孙时不调用它，只做逐项清理。
    """
    if os.environ.get("CODEX_PURGE_SKIP_OFFICIAL") == "1":
        return
    codex_bin = shutil.which("codex")
    if not codex_bin:
        return
    raw_timeout = os.environ.get("CODEX_PURGE_OFFICIAL_TIMEOUT_SECONDS", "15")
    if not raw_timeout.isdigit():
        raise RuntimeError("CODEX_PURGE_OFFICIAL_TIMEOUT_SECONDS must be an integer")
    timeout = int(raw_timeout)
    covered = set()
    for sid in ids:
        if sid in covered:
            continue
        spawned = _spawned_threads(state_db, sid)
        if spawned is None:
            continue
        others = sorted(spawned.difference(ids))
        if others:
            note(f"kept {len(others)} sub-agent thread(s) spawned by {sid}: {', '.join(others)}")
            continue
        try:
            proc = subprocess.run(
                [codex_bin, "delete", "--force", sid],
                capture_output=True, timeout=timeout,
            )
            if proc.returncode == 0:
                covered.update(spawned)
        except subprocess.TimeoutExpired:
            note(f"official codex delete timed out for {sid}; continuing with byte-level cleanup")


def _scrub_global_state(home: Path, ids: List[str]) -> None:
    """Desktop 的 JSON 和 SQLite 可同时存在。"""
    clean = _state_scrubber(ids)
    for path in _global_state_files(home, include_backups=True):
        _read_global_state(path)
        def without_targets(raw: bytes, path=path) -> Optional[bytes]:
            data = _parse_global_state(raw, path)
            if isinstance(data, dict):
                cleaned = _without_removed((key, clean(key, value)) for key, value in data.items())
            else:
                cleaned = clean("", data)
            return None if cleaned == data else json.dumps(cleaned, ensure_ascii=False).encode()

        rewrite_file(path, without_targets)
    _apply_with(home / ".codex-global-state.sqlite", lambda conn: _global_settings_statements(conn, ids))


def _scrub_desktop_logs(logs_dir: Path, ids: List[str]) -> None:
    needles = [sid.encode() for sid in ids]

    def without_targets(raw: bytes) -> Optional[bytes]:
        if not any(needle in raw for needle in needles):
            return None
        return b"".join(line for line in io.BytesIO(raw) if not any(needle in line for needle in needles))

    for path in logs_dir.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            rewrite_file(path, without_targets)
        except (PermissionError, RuntimeError):
            continue  # 读不了、或一直有人在写的文件由最后的残留扫描报告


def refresh_chatgpt(restart_app: bool = False, note=print) -> int:
    """清 ChatGPT 云端对话的本地列表缓存与同步水位，不删除会话正文。"""
    home = codex_home()
    catalog_dbs = _catalog_dbs(home)
    if not catalog_dbs:
        raise RuntimeError(f"catalog db missing: {home / 'sqlite'} (codex.db or codex-dev.db)")
    _refuse_broken_stores(_catalog_dbs(home, include_backups=True))

    note("desktop catalog stores: " + ", ".join(str(db) for db in catalog_dbs))
    note("chatgpt_cache_rows=" + _catalog_count(
        catalog_dbs, "SELECT count(*) FROM local_thread_catalog WHERE source_kind='chatgpt'"
    ))

    is_real_home = home == Path.home() / ".codex"
    if is_real_home and safety.app_running(APP_NAME) and not restart_app:
        raise RuntimeError(f"{APP_NAME} is running; close it first or add --restart-app")
    # --restart-app 在真实 home 上总会（重新）打开 App：原本在运行就退出后重开，
    # 原本没运行也在清完后打开，好等它从云端重拉列表
    relaunch = restart_app and is_real_home
    reopen_failed: set = set()
    with ExitStack() as stack:
        if relaunch and not safety.quit_apps(
            {APP_NAME}, True, "--restart-app", stack, note, set(), reopen_failed,
        ):
            stack.callback(safety.reopen_app, APP_NAME, note, reopen_failed)
        for db in _catalog_dbs(home, include_backups=True):
            _apply_with(db, lambda c: _catalog_statements(c, [], resync=True))

    if relaunch and not reopen_failed:
        synced = False
        for _ in range(30):
            states = []
            for db in _catalog_dbs(home):
                rows = _count(db, "SELECT count(*) FROM local_thread_catalog WHERE source_kind='chatgpt'")
                missing = _count(
                    db, "SELECT count(*) FROM local_thread_catalog "
                    "WHERE source_kind='chatgpt' AND missing_candidate=1",
                )
                complete = _count(
                    db, "SELECT COALESCE(max(initial_build_complete),0) "
                    f"FROM local_thread_catalog_sync_state WHERE {_CHATGPT_HOST_SQL}",
                )
                states.append((db, rows, missing, complete))
            # 两库可能来自不同版本，只要当前 App 写入的库已同步就无需等旧库。
            if any(rows != UNREADABLE and missing == "0" and complete == "1"
                   for _, rows, missing, complete in states):
                synced = True
                break
            time.sleep(2)
        for db, rows, missing, complete in states:
            note(f"{db}: chatgpt_rows={rows} missing_candidates={missing} initial_sync_complete={complete}")
        if not synced:
            raise RuntimeError(
                "ChatGPT list sync not verified within 60s; cache was cleared and the app reopened; "
                "check the app's sync status before retrying"
            )
    else:
        note("cache cleared; the list will be re-pulled on next app launch")
    return 0
