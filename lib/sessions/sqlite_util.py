"""Codex 存储与残留扫描共用的 SQLite 库操作。

写路径统一走 apply_statements：secure_delete + BEGIN IMMEDIATE 事务 +
WAL checkpoint + VACUUM，保证删行即抹字节、不留 WAL 残影；需要保留数据库布局
的元数据更新可显式关闭 VACUUM。
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Iterable, List, Optional, Tuple


def connect(db: Path, readonly: bool = False, immutable: bool = False) -> sqlite3.Connection:
    """``immutable`` 只在只读打开时有意义：让 SQLite 完全忽略 WAL / 锁，把主库
    文件当静态快照读。调用方必须先自证「库确实静止」，否则会读到旧页。"""
    if readonly:
        query = "mode=ro&immutable=1" if immutable else "mode=ro"
        conn = sqlite3.connect(f"{db.absolute().as_uri()}?{query}", uri=True, timeout=10)
    else:
        conn = sqlite3.connect(str(db), timeout=10)
        conn.isolation_level = None  # autocommit：事务显式管理（VACUUM 不能在事务内）
    conn.row_factory = sqlite3.Row
    return conn


def db_present(db: Path) -> bool:
    """库在不在。链接失效、不是普通文件、目录读不了都算「在」：读不出不等于没有数据。"""
    try:
        db.lstat()
    except FileNotFoundError:
        return db.parent.is_symlink() and not db.parent.exists()
    except OSError:
        return True
    return True


_CANTOPEN = "unable to open database file"
_LOCKED = ("database is locked", "database is busy")


def _probe(db: Path, immutable: bool) -> sqlite3.Connection:
    """打开并真读一次：WAL 侧文件打不开是在**第一条查询**而不是 connect() 时报错。"""
    conn = connect(db, readonly=True, immutable=immutable)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _has_sidecars(db: Path) -> bool:
    return any(db_present(Path(f"{db}{suffix}")) for suffix in ("-wal", "-shm", "-journal"))


def _wal_without_sidecars(db: Path) -> bool:
    """SQLite 文件头偏移 18、19 处均为 2 表示 WAL 模式。普通库仍走带锁读。"""
    if _has_sidecars(db):
        return False
    try:
        with db.open("rb", buffering=0) as stream:
            return stream.read(20)[18:20] == b"\x02\x02"
    except OSError as exc:
        raise sqlite3.OperationalError(str(exc)) from exc


def is_quiescent(db: Path, *, require_idle: bool = False) -> bool:
    """库静止 = 没有日志或共享内存文件，且没有别的进程以可写方式持有它。

    普通查询允许只读监听，require_idle 则要求其他进程没有打开该库。
    """
    if _has_sidecars(db):
        return False
    from . import safety  # 延迟导入：safety 也依赖本模块

    check = safety.find_holders if require_idle else safety.find_writers
    return not any(pid != os.getpid() for pid in check([db]))


def quiescent_dbs(dbs: Iterable[Path]) -> set[Path]:
    """Batch-check which DBs are quiescent (no ``-wal``/``-shm`` and no foreign writable FD).

    Runs ``safety.find_writers`` once across all sidecar-free DBs, avoiding per-DB
    ``lsof`` subprocesses during bulk metadata scans.
    """
    no_sidecars = [db for db in dbs if not _has_sidecars(db)]
    if not no_sidecars:
        return set()
    from . import safety  # 延迟导入：safety 也依赖本模块

    me = os.getpid()
    if any(pid != me for pid in safety.find_writers(no_sidecars)):
        return {db for db in no_sidecars if is_quiescent(db)}
    return set(no_sidecars)


def connect_readonly_retry(
    db: Path,
    attempts: int = 4,
    delay: float = 0.25,
    quiescent: Optional[set] = None,
    *,
    require_idle: bool = False,
) -> sqlite3.Connection:
    """静止的 WAL 库直接读快照。部分 SQLite 在 mode=ro 下也会创建 -wal/-shm。

    侧文件已存在时必须让 SQLite 读取尚未回写的数据。Codex 清理还要求快照
    没有其他持有者，普通查询允许只读监听。
    """
    last: Optional[sqlite3.Error] = None
    try:
        db = db.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise sqlite3.OperationalError(str(exc)) from exc
    if not db.is_file():
        raise sqlite3.OperationalError(f"not a regular SQLite file: {db}")
    for i in range(attempts):
        try:
            if _wal_without_sidecars(db):
                checked = not require_idle and quiescent is not None and db in quiescent
                if not checked and not is_quiescent(db, require_idle=require_idle):
                    raise sqlite3.OperationalError(_CANTOPEN)
                # 批量探测后或打开快照期间，有写入者可能重新创建 WAL。
                if not _has_sidecars(db):
                    conn = _probe(db, immutable=True)
                    if not _has_sidecars(db):
                        return conn
                    conn.close()
            return _probe(db, immutable=False)
        except sqlite3.OperationalError as exc:
            last = exc
            message = str(exc)
            if _CANTOPEN not in message and not any(marker in message for marker in _LOCKED):
                raise
            if i < attempts - 1:
                time.sleep(delay)
    assert last is not None
    raise last


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return bool(row[0])


def column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    if not table_exists(conn, table):
        return False
    return any(
        r["name"] == column
        for r in conn.execute(f"PRAGMA table_info('{table}')").fetchall()
    )


def placeholders(ids: List[str]) -> str:
    return ",".join("?" for _ in ids) or "''"


def any_of(clause: str, count: int) -> str:
    """``count`` 个相同条件的 OR，按二分加括号。

    平铺的 ``a OR b OR …`` 每多一项表达式就深一层，约 1000 项会撞上 SQLite 的
    深度上限（Expression tree is too large）。
    """
    if count <= 1:
        return clause
    half = count // 2
    return f"({any_of(clause, half)} OR {any_of(clause, count - half)})"


def apply_statements(
    db: Path, statements, foreign_keys: bool = False, vacuum: bool = True
) -> None:
    """在一个库上跑一批 (sql, params)；库文件不存在时静默跳过。"""
    if not db.is_file():
        return
    try:
        conn = connect(db)
        try:
            conn.execute("PRAGMA secure_delete=ON")
            if foreign_keys:
                conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for sql, params in statements:
                    conn.execute(sql, params)
                conn.execute("COMMIT")
            except sqlite3.Error:
                conn.execute("ROLLBACK")
                raise
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if vacuum:
                conn.execute("VACUUM")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise RuntimeError(f"SQLite cleanup failed: {db}: {exc}") from exc


def apply_with(db: Path, build, foreign_keys: bool = False) -> None:
    """打开库（只读）→ build(conn) 生成语句表 → apply_statements 执行。"""
    if not db.is_file():
        return
    try:
        conn = connect_readonly_retry(db)
        try:
            statements = build(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise RuntimeError(f"SQLite cleanup failed: {db}: {exc}") from exc
    if statements:
        apply_statements(db, statements, foreign_keys=foreign_keys)


UNREADABLE = "unreadable"


def count(db: Path, sql: str, params=()) -> str:
    """计数字符串；库缺席记 "0"，读不了（重试后仍失败）记 ``UNREADABLE``。"""
    if not db.is_file():
        return "0"
    try:
        conn = connect_readonly_retry(db)
        try:
            return str(conn.execute(sql, params).fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return UNREADABLE


_OWN_ROW_COLUMNS = ("id", "thread_id", "session_id", "conversation_id")


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def count_thread_rows(
    db: Path, table: str, column: str, ids: List[str], own_ids: set
) -> str:
    """从同一查询取得行数和确切归属 ID；读取当前 WAL，未知结果不当作零。"""
    try:
        db.stat()
    except FileNotFoundError:
        return "0"
    except OSError:
        return UNREADABLE
    try:
        conn = connect_readonly_retry(db)
        try:
            quoted_column = f"owned.{_quote_identifier(column)}"
            rows = conn.execute(
                f"SELECT {quoted_column}, COUNT(*) FROM {_quote_identifier(table)} AS owned "
                f"WHERE {quoted_column} IN ({placeholders(ids) if ids else 'NULL'}) "
                f"GROUP BY {quoted_column}",
                ids,
            ).fetchall()
            own_ids.update(row[0] for row in rows)
            return str(sum(row[1] for row in rows))
        finally:
            conn.close()
    except sqlite3.Error:
        return UNREADABLE


def mentions(
    db: Path, ids: List[str], own_ids: Optional[set] = None
) -> Optional[List[Tuple[str, str, int, bool]]]:
    """库里哪些 表.列 还含任一 id：[(table, column, 行数, 是否本体行)]。

    「本体行」= 列名是 id / thread_id / session_id 且整列值恰等于某个 id——
    那是目标 session 自己的记录没删干净；其它命中只是别的记录提到了它
    （子线程的标题、沙箱路径、回填游标……）。``own_ids`` 收集确切命中的
    本体行 id。``jobs.job_key`` 仅在同一行 ``kind='memory_stage1'`` 时
    也是本体归属；其它任务的 job_key 只是引用。读不了返回 None。"""
    if not db.is_file() or not ids:
        return []
    like = [f"%{sid}%" for sid in ids]
    try:
        conn = connect_readonly_retry(db)
        try:
            found: List[Tuple[str, str, int, bool]] = []
            tables = [
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for table in tables:
                quoted_table = _quote_identifier(table)
                columns = [r[1] for r in conn.execute(f"PRAGMA table_info({quoted_table})")]
                for column in columns:
                    quoted_column = _quote_identifier(column)
                    where = any_of(f"CAST({quoted_column} AS TEXT) LIKE ?", len(ids))
                    hits = conn.execute(
                        f'SELECT count(*) FROM {quoted_table} WHERE {where}', like
                    ).fetchone()[0]
                    if not hits:
                        continue
                    own = False
                    stage1_job_key = table == "jobs" and column == "job_key" and "kind" in columns
                    if column in _OWN_ROW_COLUMNS or stage1_job_key:
                        predicate = f"CAST({quoted_column} AS TEXT) IN ({placeholders(ids)})"
                        if stage1_job_key:
                            predicate += " AND kind = 'memory_stage1'"
                        matched = conn.execute(
                            f'SELECT DISTINCT CAST({quoted_column} AS TEXT) FROM {quoted_table} WHERE {predicate}', ids
                        ).fetchall()
                        own = bool(matched)
                        if own_ids is not None:
                            own_ids.update(row[0] for row in matched)
                    found.append((table, column, int(hits), own))
            return found
        finally:
            conn.close()
    except sqlite3.Error:
        return None
