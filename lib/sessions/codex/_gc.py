"""gc（回收无主 / 过期衍生物；分档定义见 sessions/gc.py 模块 docstring）。"""
from __future__ import annotations

import os
import sqlite3
from functools import partial
from pathlib import Path
from typing import (
    Iterable,
    List,
    Optional,
)


from .. import safety
from ..model import (
    GcItem,
    dir_size,
    inside,
    is_uuid,
    older,
)
from ..sqlite_util import (
    column_exists as _column_exists,
    db_present as _db_present,
    placeholders as _placeholders,
    table_exists as _table_exists,
)

from ._common import (
    APP_NAME,
    _catalog_dbs,
    _global_state_files,
    _prune_empty_parents,
    _ro,
    _settings_statement,
    _store_inside_home,
    codex_home,
    config_file,
    desktop_logs_dir,
    global_state_file,
    projectless_root,
)
from ._discover import (
    _UNKNOWN_THREADS,
    _catalog,
    _cloud_list_complete,
    _live_thread_state,
)
from ._workdirs import (
    _PRIVACY_HINT,
    _cloud_ids,
    _dead_trust_entries,
    _drop_missing_trust_entries,
    _drop_projectless_refs,
    _projectless_settings,
    _projectless_state,
    _projectless_workdirs,
    _prune_projectless_date,
    _used_paths,
    _without_dead_refs,
    _workdir_unused,
    _workdir_users,
)

# 引用 thread id 的从属库与表（表名/列名 2026-09-05 用 PRAGMA table_info 在真实
# 库上逐个核实；state_5.sqlite 的 threads 是真相源，属 C 档，永不由 gc 动）
_GC_THREAD_TABLES = {
    "thread_history_1.sqlite": (
        ("thread_realtime_items", "thread_id"),
        ("thread_items", "thread_id"),
        ("thread_turns", "thread_id"),
        ("thread_history_projection_state", "thread_id"),
    ),
    "goals_1.sqlite": (
        ("thread_goal_continuation_deferrals", "thread_id"),
        ("thread_goals", "thread_id"),
    ),
    "queue_1.sqlite": (
        ("queued_items", "thread_id"),
        ("queued_thread_revisions", "thread_id"),
    ),
    "memories_1.sqlite": (
        ("stage1_outputs", "thread_id"),
    ),
}


_ID_CHUNK = 400          # DELETE ... IN (?) 的单批上限，避免撞 SQLite 变量数上限


_DATE_PART_LEN = {1: 4, 2: 2, 3: 2}   # sessions/YYYY/MM/DD 各层的名字长度


def _still_gone(home: Path, ids: Iterable[str]) -> bool:
    """删除前再问一次：这些 thread 现在仍然都不存在吗？判断不出来抛 RuntimeError。"""
    state = _live_thread_state(home)
    if state is None:
        raise RuntimeError(_UNKNOWN_THREADS)
    return (state[0] | _cloud_ids(home)).isdisjoint(ids)


def _dead_ids(conn, table: str, column: str, live: set) -> List[str]:
    if not _table_exists(conn, table):
        return []
    try:
        rows = conn.execute(f"SELECT DISTINCT {column} FROM {table}").fetchall()
    except sqlite3.Error:
        return []
    return sorted({r[0] for r in rows if r[0] and r[0] not in live})


def _chunks(ids: List[str]) -> List[List[str]]:
    return [ids[i:i + _ID_CHUNK] for i in range(0, len(ids), _ID_CHUNK)]


def _date_dirs(base: Path) -> List[Path]:
    """``base/YYYY/MM/DD`` 形状的叶子日期目录。"""
    if not base.is_dir():
        return []
    found = []
    for path in sorted(base.glob("*/*/*")):
        parts = path.relative_to(base).parts
        shaped = all(
            part.isdigit() and len(part) == _DATE_PART_LEN[index + 1]
            for index, part in enumerate(parts)
        )
        if shaped and path.is_dir() and not path.is_symlink() and inside(path, base):
            found.append(path)
    return found


def _entries(directory: Path) -> Optional[List[Path]]:
    """目录内容；读不了返回 None，不能当成空目录。"""
    try:
        return sorted(directory.iterdir())
    except OSError:
        return None


def _empty_date_dirs(base: Path) -> List[Path]:
    """``base/YYYY/MM/DD`` 里没有任何内容的叶子目录（rollout / 产出被删后的空壳）。"""
    return [path for path in _date_dirs(base) if _entries(path) == []]


def _remove_empty_date_dir(path: Path, stop: Path) -> None:
    """只用 rmdir：扫描之后有新文件写进来时删除失败，绝不连新文件一起删。"""
    if not inside(path, stop):
        raise OSError(f"cannot remove {path}: a symlink leads outside {stop}")
    path.rmdir()
    _prune_empty_parents(path, stop)


def _protected_charts(home: Path, live: set) -> tuple:
    """``(还有主人的图表目录名, 云端列表是否完整)``；云端对话的 id 也算活口。"""
    try:
        kinds_by_id = _catalog(home, strict=True)[0]
    except RuntimeError:
        return set(live), False
    cloud = {tid for tid, kinds in kinds_by_id.items() if "chatgpt" in kinds}
    return live | cloud, _cloud_list_complete(home)


def _chart_unowned(home: Path, thread_id: str) -> bool:
    state = _live_thread_state(home)
    if state is None:
        raise RuntimeError(_UNKNOWN_THREADS)
    protected, complete = _protected_charts(home, state[0])
    return complete and thread_id not in protected


def _orphan_visualizations(vis_dir: Path, protected: set) -> List[Path]:
    """``visualizations/YYYY/MM/DD/<thread id>/`` 里 id 已不在 protected 中的目录。"""
    if not vis_dir.is_dir():
        return []
    found = []
    for date_dir in _date_dirs(vis_dir):
        for path in _entries(date_dir) or []:
            if path.is_dir() and not path.is_symlink() and is_uuid(path.name) and path.name not in protected:
                found.append(path)
    return found


def _gc_db_items(home: Path, live: set, db_open) -> List[GcItem]:
    """A 档库规则：从属库与 Desktop 列表缓存里引用已消失 thread 的行。

    ``live`` 是现存的 thread 加上云端对话。

    ``db_open(db)`` 决定库能不能读（返回只读连接或 None）：真正回收时它带着
    持有者门禁，ChatGPT 运行时的只读估算则不带（见 ``_blocked_cleanup``）。
    """
    items: List[GcItem] = []
    # A：从属库里引用已消失 thread 的行
    for name, tables in _GC_THREAD_TABLES.items():
        db = home / name
        conn = db_open(db)
        if conn is None:
            continue
        try:
            statements = []
            rows = 0
            gone = set()
            for table, column in tables:
                dead = _dead_ids(conn, table, column, live)
                if not dead:
                    continue
                gone.update(dead)
                rows += len(dead)
                for chunk in _chunks(dead):
                    statements.append((
                        f"DELETE FROM {table} WHERE {column} IN ({_placeholders(chunk)})",
                        chunk,
                    ))
            # jobs 是全局记忆整理任务簿记，行本身不属于任何 thread：
            # 只把指向死 thread 的 worker_id 置空，不删行（与 purge 同处理）
            if name == "memories_1.sqlite" and _column_exists(conn, "jobs", "worker_id"):
                dead = _dead_ids(conn, "jobs", "worker_id", live)
                gone.update(dead)
                rows += len(dead)
                for chunk in _chunks(dead):
                    statements.append((
                        "UPDATE jobs SET worker_id=NULL WHERE worker_id IN "
                        f"({_placeholders(chunk)})",
                        chunk,
                    ))
        finally:
            conn.close()
        if statements:
            items.append(GcItem(
                agent="codex", category=f"{name} 失效行",
                db=db, statements=tuple(statements), count=rows,
                check=partial(_still_gone, home, gone),
            ))

    # A：Desktop 对话列表缓存里指向已消失 thread 的本地来源行
    # （source_kind='chatgpt' 是云端对话的镜像，本地没有 thread 很正常，属 C 档）
    for catalog in _catalog_dbs(home):
        conn = db_open(catalog)
        if conn is not None:
            try:
                dead = []
                if _table_exists(conn, "local_thread_catalog"):
                    dead = sorted({
                        row["thread_id"] for row in conn.execute(
                            "SELECT thread_id FROM local_thread_catalog "
                            "WHERE source_kind IS NULL OR source_kind <> 'chatgpt'"
                        ) if row["thread_id"] and row["thread_id"] not in live
                    })
                bump = _table_exists(conn, "local_thread_catalog_metadata")
            finally:
                conn.close()
            if dead:
                statements = [
                    (
                        "DELETE FROM local_thread_catalog WHERE thread_id IN "
                        f"({_placeholders(chunk)})",
                        chunk,
                    )
                    for chunk in _chunks(dead)
                ]
                if bump:
                    # 改了目录就得推进版本号，否则 Desktop 认为缓存未变
                    statements.append((
                        "UPDATE local_thread_catalog_metadata "
                        "SET catalog_revision=catalog_revision+1 WHERE id=1",
                        (),
                    ))
                items.append(GcItem(
                    agent="codex", category="catalog 失效行",
                    db=catalog, statements=tuple(statements), count=len(dead),
                    check=partial(_still_gone, home, dead),
                ))

    # A：Desktop 状态库里指向已消失 thread 的 projectless 死引用（JSON 文件里的另算一条）
    settings = home / ".codex-global-state.sqlite"
    conn = db_open(settings)
    if conn is not None:
        try:
            statements, dead = [], []
            for scope, key, raw, data in _projectless_settings(conn):
                cleaned, gone = _without_dead_refs(data, live)
                if gone:
                    dead += gone
                    statements.append(_settings_statement(scope, key, raw, *cleaned.values()))
        finally:
            conn.close()
        if statements:
            items.append(GcItem(
                agent="codex", category="projectless 死引用",
                db=settings, statements=tuple(statements), count=len(dead),
                check=partial(_still_gone, home, dead),
            ))
    return items


def _gc_logs_item(home: Path, older_than: float, db_open) -> Optional[GcItem]:
    """B 档：logs_2.sqlite 的老日志行（ts 为 unix 秒，2026-09-05 在真实库上核实）。"""
    logs_db = home / "logs_2.sqlite"
    conn = db_open(logs_db)
    if conn is None:
        return None
    try:
        rows = 0
        if _column_exists(conn, "logs", "ts"):
            rows = conn.execute(
                "SELECT count(*) FROM logs WHERE ts < ?", (int(older_than),)
            ).fetchone()[0]
    except sqlite3.Error:
        rows = 0
    finally:
        conn.close()
    if not rows:
        return None
    return GcItem(
        agent="codex", category="logs_2 过期日志行", tier="B", db=logs_db,
        statements=(("DELETE FROM logs WHERE ts < ?", (int(older_than),)),),
        count=rows,
    )


def _gc_projectless_refs_item(home: Path, state_file: Path, state_data: dict, live: set) -> Optional[GcItem]:
    """A 档：global-state 里指向已消失 thread 的 projectless 死引用。"""
    _cleaned, dead = _without_dead_refs(state_data, live)
    if not dead:
        return None
    return GcItem(
        agent="codex", category="projectless 死引用", count=len(dead),
        apply=partial(_drop_projectless_refs, home, state_file),
    )


def _unknown_cleanup_has_candidate(home: Path, live: set, state_data: Optional[dict]) -> bool:
    """云端列表未知时，只为确定存在的本地死行发出跳过告警。"""
    if isinstance(state_data, dict):
        _cleaned, dead = _without_dead_refs(state_data, live)
        if dead:
            return True
    try:
        return bool(_gc_db_items(home, live, _ro))
    except sqlite3.Error:
        return False


def _blocked_cleanup(home: Path, older_than, live_state, state_file: Path, state_data) -> tuple:
    """ChatGPT 运行时的只读估算：没被挡住的话，库清理 / global-state 清理有没有候选？

    返回 ``(库有候选, global-state 有候选)``。只读、不看持有者（ChatGPT 自己的
    app-server 必然开着这些库，读不受影响），算出的条目随即丢弃。读不出来（库
    打不开、state_5 读不出、SQL 出错）一律按「有候选」算，与估算前的行为一致。
    """
    if live_state is None:
        live_state = _live_thread_state(home)
    if live_state is None:
        return True, False
    try:
        live = live_state[0] | _cloud_ids(home)
    except RuntimeError:
        db_pending = _gc_logs_item(home, older_than, _ro) is not None if older_than is not None else False
        return db_pending, False
    unreadable: List[Path] = []

    def peek(db: Path):
        if not _db_present(db):
            return None
        conn = _ro(db)
        if conn is None:
            unreadable.append(db)
        return conn

    try:
        db_pending = bool(_gc_db_items(home, live, peek))
        if not db_pending and older_than is not None:
            db_pending = _gc_logs_item(home, older_than, peek) is not None
    except sqlite3.Error:
        db_pending = True
    db_pending = db_pending or bool(unreadable)
    state_pending = (
        state_data is not None
        and _gc_projectless_refs_item(home, state_file, state_data, live) is not None
    )
    return db_pending, state_pending


def gc_candidates(older_than: Optional[float] = None, note=print, blocked=None) -> List[GcItem]:
    """Codex 的回收候选。older_than 为 cutoff（unix 秒）时附带 B 档。

    库操作的两道门禁：ChatGPT 运行中、或库被别的进程开着（有的宿主
    会常驻一个后台 ``codex app-server``），都整库跳过——它们的内存态会把删掉的
    行写回，删了等于没删。ChatGPT 运行时先只读估算一遍「没被挡住会有哪些候选」
    （``_blocked_cleanup``），确实有候选才告警并把它记进 ``blocked``（给
    ``gc --force`` 决定要退出哪些 App）；估算结果不进本次的删除列表。
    """
    home = codex_home()
    items: List[GcItem] = []

    def add_path(category: str, path: Path, root: Path, tier: str = "A", after=None, check=None) -> None:
        items.append(GcItem(
            agent="codex", category=category, tier=tier, path=path,
            size=dir_size(path), after=after, check=check, root=root,
        ))

    is_real_home = home == Path.home() / ".codex"
    app_blocked = is_real_home and safety.app_running(APP_NAME)

    def db_open(db: Path):
        """库可动吗？返回只读连接，或 None（不存在 / 读不出 / 被门禁挡住）。"""
        if app_blocked or not _db_present(db):
            return None
        if not db.is_file() or not _store_inside_home(db, home):
            note(f"warning: skipped {db}: unsafe or broken SQLite store")
            return None
        holders = [pid for pid in safety.find_holders([db]) if pid != os.getpid()]
        if holders:
            parent = safety.parent_app(holders[0])
            note(
                f"warning: skipped {db.name}: open by pid={holders[0]}"
                + (f" (spawned by {parent})" if parent else "")
            )
            return None
        return _ro(db)

    # 无项目工作目录的根：读不到（macOS「文稿」权限）就整块跳过，不算失败
    root = projectless_root()
    if root is not None:
        try:
            if not root.is_dir():
                root = None
        except PermissionError:
            note(_PRIVACY_HINT)
            root = None
        except OSError:
            root = None

    live_state = _live_thread_state(home) if root is not None or not app_blocked else None
    local_live = None if live_state is None else live_state[0]
    live = None if app_blocked or local_live is None else local_live
    cloud_unknown = False
    if live is not None:
        try:
            live = live | _cloud_ids(home)
        except RuntimeError:
            cloud_unknown = True
            live = None
    if live is None and not app_blocked and home.is_dir() and local_live is None:
        note(f"warning: {_UNKNOWN_THREADS}; skipping codex database cleanup")
    if live_state is not None and cloud_unknown:
        if _unknown_cleanup_has_candidate(home, local_live, _projectless_state(global_state_file())):
            note(
                "warning: cannot read the local ChatGPT chat list: it is not fully synced or cannot be read; "
                "skipping codex database and projectless reference cleanup"
            )

    if live is not None:
        items.extend(_gc_db_items(home, live, db_open))

    # A：sessions/YYYY/MM/DD 空目录链（rollout 删干净后剩的日期骨架）
    sessions_dir = home / "sessions"
    for directory in _empty_date_dirs(sessions_dir):
        items.append(GcItem(
            agent="codex", category="空日期目录", path=directory, size=0,
            apply=partial(_remove_empty_date_dir, directory, sessions_dir),
        ))

    # A：visualizations/YYYY/MM/DD/<thread id>/ 里主人已不在的图表产出目录，
    # 与空掉的日期骨架。live_state 读不出、或云端列表不完整时整条跳过
    vis_dir = home / "visualizations"
    if live_state is not None:
        protected, complete = _protected_charts(home, live_state[0])
        orphans = _orphan_visualizations(vis_dir, protected)
        if orphans and not complete:
            note(
                f"warning: skipped {len(orphans)} visualizations dir(s): the local ChatGPT chat list"
                " is missing or not fully synced, so they may belong to cloud chats"
            )
            orphans = []
        for directory in orphans:
            add_path(
                "visualizations 孤儿目录", directory, vis_dir,
                after=lambda path, stop=vis_dir: _prune_empty_parents(path, stop),
                check=partial(_chart_unowned, home, directory.name),
            )
    # 只剩孤儿的日期目录不在此列：孤儿那条的 after 会顺带收走它
    for directory in _empty_date_dirs(vis_dir):
        items.append(GcItem(
            agent="codex", category="空日期目录", path=directory, size=0,
            apply=partial(_remove_empty_date_dir, directory, vis_dir),
        ))

    # A：Desktop「无项目对话」删掉后留下的工作目录（连同产出），与 global-state
    # 里的死引用。live_state 读不出（None）时两条全跳——不知道谁还活着就绝不动
    # 别人的目录。
    # （config.toml 那条只看路径在不在磁盘上，不依赖活口判定，放在下面独立执行）
    state_file = global_state_file()
    state_data = _projectless_state(state_file) if state_file.is_file() else None
    if app_blocked:
        # 只在「没被挡住就真有东西可清」时才算被挡：没候选就不告警，--force
        # 也不必为它退出 ChatGPT。估算结果只用来判定，不进本次的删除列表
        db_pending, state_pending = _blocked_cleanup(
            home, older_than, live_state, state_file, state_data,
        )
        if (db_pending or state_pending) and blocked is not None:
            blocked.add(APP_NAME)
        if db_pending:
            note(
                f"warning: {APP_NAME} is running; skipping all codex database cleanup; "
                f"quit {APP_NAME} first or add --force"
            )
        if state_pending:
            note(
                f"warning: {APP_NAME} is running; "
                f"skipping {state_file.name} projectless cleanup; "
                f"quit {APP_NAME} first or add --force"
            )
    doomed: set = set()
    if live_state is not None:
        if root is not None:
            heads: dict = {}
            unknown_users = ""
            try:
                protected = _used_paths(_workdir_users(home, heads=heads))
            except RuntimeError as exc:
                protected, unknown_users = set(), str(exc)
            try:
                workdirs = _projectless_workdirs(root, protected)
            except PermissionError:
                note(_PRIVACY_HINT)
                workdirs = []
            except OSError:
                workdirs = []
            if workdirs and unknown_users:
                note(f"warning: skipped projectless working directories in {root}: {unknown_users}")
                workdirs = []
            for workdir in workdirs:
                doomed.add(str(workdir))
                add_path(
                    "无项目工作目录（无主）", workdir, root,
                    after=lambda path, stop=root: _prune_projectless_date(path, stop),
                    check=partial(_workdir_unused, home, root, workdir, heads),
                )

        # App 运行中不动 global-state：它的内存态会把删掉的键原样写回
        if live is not None:
            # 旧版 Desktop 可能仍留下无前导点的状态文件。每个文件都要纳入
            # 回收候选，否则其中的死引用会永久存在，也可能继续影响目录归属判断。
            for state_path in _global_state_files(home):
                state = _projectless_state(state_path)
                if state is None:
                    continue
                refs_item = _gc_projectless_refs_item(home, state_path, state, live)
                if refs_item is not None:
                    items.append(refs_item)

    # A：config.toml 里指向已不存在（含本轮就要删掉的）工作目录的 trust 条目
    config = config_file()
    if root is not None and config.is_file():
        dead_trust = _dead_trust_entries(config, root, doomed)
        if dead_trust:
            items.append(GcItem(
                agent="codex", category="失效 trust 条目", count=len(dead_trust),
                apply=partial(_drop_missing_trust_entries, config, set(dead_trust)),
            ))

    if older_than is None:
        return items

    # B：迁移时留下的备份库（.bak-* 及其 -shm / -wal 伴生文件）；
    # 只认数据库的备份，用户自己留的 config.toml.bak-* 之类不动
    backups = [
        path for base in (home, home / "sqlite") for pattern in ("*.sqlite.bak-*", "*.db.bak-*")
        for path in sorted(base.glob(pattern))
    ]
    for backup in backups:
        try:
            if backup.is_symlink() or not inside(backup, home):
                note(f"warning: skipped {backup}: unsafe backup symlink")
                continue
            if not backup.is_file() or backup.stat().st_mtime >= older_than:
                continue
        except OSError:
            continue
        add_path("备份库过期", backup, home, tier="B", check=partial(older, backup, older_than))

    # B：shell_snapshots/*（按时间戳命名，不参与任何判定）
    snapshots = home / "shell_snapshots"
    if snapshots.is_dir():
        for entry in sorted(snapshots.iterdir()):
            try:
                if entry.stat().st_mtime >= older_than:
                    continue
            except OSError:
                continue
            add_path(
                "shell_snapshots 过期", entry, snapshots, tier="B", check=partial(older, entry, older_than),
            )

    # B：logs_2.sqlite 的老日志行
    logs_item = _gc_logs_item(home, older_than, db_open)
    if logs_item is not None:
        items.append(logs_item)

    # B：ChatGPT Desktop 的滚动日志
    logs_dir = desktop_logs_dir()
    if logs_dir is not None and logs_dir.is_dir():
        for path in sorted(logs_dir.rglob("*")):
            try:
                if not path.is_file() or path.stat().st_mtime >= older_than:
                    continue
            except OSError:
                continue
            add_path("Desktop 日志过期", path, logs_dir, tier="B", check=partial(older, path, older_than))

    return items
