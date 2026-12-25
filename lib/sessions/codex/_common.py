"""Codex 存储路径、SQLite 安全写回、rollout 与 global-state 公共工具。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import (
    Iterable,
    List,
    Optional,
)


from .. import safety
from ..sqlite_util import (
    UNREADABLE,
    apply_statements as _sql_apply,
    apply_with as _sql_apply_with,
    connect_readonly_retry as _connect_ro,
    count as _count,
    db_present as _db_present,
    table_exists as _table_exists,
)


APP_NAME = "ChatGPT"


_MEMORY_DB_NAMES = ("memories_1.sqlite", "memories_v2_1.sqlite")


_CHATGPT_HOST_SQL = "(host_id = 'chatgpt' OR host_id LIKE 'chatgpt:%')"


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def desktop_logs_dir() -> Optional[Path]:
    return safety.macos_path("CODEX_DESKTOP_LOG_DIR", "Library/Logs/com.openai.codex")


def projectless_root() -> Optional[Path]:
    """「无项目对话」的工作目录根（Desktop 不选项目直接开对话时建在这里）。

    返回 None = 这台机器上没有可判定的根：``CODEX_HOME`` 被改到别处（测试 /
    沙箱）却没给 ``CODEX_PROJECTLESS_ROOT`` 时，绝不拿真实 ``~/Documents`` 顶上。
    """
    override = os.environ.get("CODEX_PROJECTLESS_ROOT")
    if override:
        return Path(override)
    if codex_home() != Path.home() / ".codex":
        return None
    return safety.macos_path("CODEX_PROJECTLESS_ROOT", "Documents/Codex")


def config_file() -> Path:
    return codex_home() / "config.toml"


def global_state_file() -> Path:
    return codex_home() / ".codex-global-state.json"


def _db_backups(db: Path) -> List[Path]:
    """迁移备份也要做写前检查，不用 is_file 过滤掉断链。"""
    return [
        p for p in sorted(db.parent.glob(f"{db.name}.bak-*"))
        if not p.name.endswith(("-shm", "-wal", "-journal"))
    ]


def _catalog_dbs(home: Path, include_backups: bool = False) -> List[Path]:
    """Desktop 新旧版本的目录库；两者并存时都检查，不凭文件名猜活动版本。

    链接失效的库也列出来，由读取方按「读不出」处理，不能当作没有这个库。
    """
    paths = []
    for name in ("codex.db", "codex-dev.db"):
        db = home / "sqlite" / name
        if _db_present(db):
            paths.append(db)
        if include_backups:
            paths.extend(_db_backups(db))
    return paths


def _catalog_count(dbs: List[Path], sql: str, params=()) -> str:
    counts = [_count(db, sql, params) for db in dbs]
    if UNREADABLE in counts:
        return UNREADABLE
    return str(sum(int(n) for n in counts))


# rollout-<时间戳>-<thread id>.jsonl。新版 Codex 把长 thread 拆成几段
# （rollout-<时间戳>-<thread id>_<段 id>.jsonl），旧的还会压缩成 .jsonl.zst：
# 文件名里的第一个 uuid 才是 thread id
_ROLLOUT_ID_RE = re.compile(r"^rollout-.*?([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")


def _rollout_id(path: Path) -> Optional[str]:
    match = _ROLLOUT_ID_RE.match(path.name)
    return match.group(1) if match else None


def _find_rollout(home: Path, session_id: str) -> Optional[Path]:
    """这个 thread 的 rollout；有几段时取文件名时间戳最新的一段。"""
    for base in (home / "sessions", home / "archived_sessions"):
        found = [
            path for path in base.rglob(f"*{session_id}*.jsonl")
            if _rollout_id(path) in (None, session_id)
        ]
        if found:
            return max(found, key=lambda path: path.name)
    return None


def _memory_dbs(home: Path) -> List[Path]:
    return [home / name for name in _MEMORY_DB_NAMES if _db_present(home / name)]


def _store_inside_home(db: Path, home: Path) -> bool:
    """SQLite 写入会跟随库文件本身的链接；允许整个 CODEX_HOME 搬到别处。"""
    try:
        target = db.resolve(strict=True)
        if home.resolve(strict=True) not in target.parents:
            return False
        return not any(Path(f"{target}{suffix}").is_symlink() for suffix in ("-wal", "-shm", "-journal"))
    except (OSError, RuntimeError):
        return False


def _refuse_broken_stores(dbs: Iterable[Path]) -> None:
    """库文件失效或指向存储根外时拒绝动手，避免误写或漏清。"""
    home = codex_home()
    for db in dbs:
        if not _db_present(db):
            continue
        if not db.is_file():
            raise RuntimeError(f"cannot read {db}: broken symlink or not a regular file; fix it and rerun")
        if not _store_inside_home(db, home):
            raise RuntimeError(f"cannot safely modify {db}: external symlink or unsafe SQLite sidecar")


def _apply_with(db: Path, build, foreign_keys: bool = False) -> None:
    # 预检与写入之间可能退出 App、执行官方删除，落库前再核对一次。
    _refuse_broken_stores([db])
    _sql_apply_with(db, build, foreign_keys=foreign_keys)


def _apply(db: Path, statements, *, vacuum: bool) -> None:
    _refuse_broken_stores([db])
    _sql_apply(db, statements, vacuum=vacuum)


_REMOVED = object()


# 对象里标明「它属于哪个 thread」的字段；session_id 不算：子线程的 session_id 是父线程的 id
_OWNER_FIELDS = ("id", "threadId", "thread_id", "conversationId", "conversation_id")


def _state_scrubber(ids: List[str], found: Optional[set] = None):
    """返回 ``clean(键, 值)``：一项 Desktop 状态剔除目标 thread 后的值，整项该删时是 ``_REMOVED``。

    JSON 文件和 SQLite settings 共用这套规则，只认对目标的引用：键名里的 id；整值就是 id
    （含 ``local:<id>``、``/local/<id>``）；路径里有一段是 id；归属字段是目标的整个对象。
    别的会话的正文只是提到 id 时保留，由最后的残留扫描列出来。``found`` 收集整值相等的
    那些 id，它们足以说明这个 thread 归 Codex。
    """
    if not ids:
        return lambda _key, value: value
    refs = {prefix + sid: sid for sid in ids for prefix in ("", "local:", "/local/")}
    part = re.compile(
        r"(?:(?<![0-9A-Za-z])|(?<=%[0-9A-Fa-f]{2}))(?:"
        + "|".join(re.escape(sid) for sid in ids) + r")(?![0-9A-Za-z])"
    )

    def exact(value) -> bool:
        if not isinstance(value, str) or value not in refs:
            return False
        if found is not None:
            found.add(refs[value])
        return True

    def in_key(key: str) -> bool:
        return exact(key) or exact(key.rsplit(":", 1)[-1]) or bool(part.search(key))

    def in_value(value: str) -> bool:
        # 有空白的可能是用户输入（如 `/review <id>`），不当作路径
        is_path = value.startswith(("/", "~/", "file:")) and not re.search(r"\s", value)
        return exact(value) or (is_path and bool(part.search(value)))

    def owned(value) -> bool:
        return isinstance(value, dict) and any([exact(value.get(field)) for field in _OWNER_FIELDS])

    def scrub(value):
        if isinstance(value, str):
            return _REMOVED if in_value(value) else value
        if isinstance(value, list):
            return [item for item in map(scrub, value) if item is not _REMOVED]
        if owned(value):
            return _REMOVED
        if isinstance(value, dict):
            return _without_removed((k, _REMOVED if in_key(k) else scrub(v)) for k, v in value.items())
        return value

    def clean(key: str, value):
        if in_key(key):
            return _REMOVED
        names = key.split(":")
        if isinstance(value, dict):
            if "electron-persisted-atom-state" in names:
                return _without_removed((k, clean(k, v)) for k, v in value.items())
            if "prompt-history" in names:
                # 每个线程的键下是它自己的提示词正文，可能逐字引用其它线程 ID
                return {
                    k: [item for item in v if not owned(item)] if isinstance(v, list) else v
                    for k, v in value.items() if not exact(k)
                }
            if "desktop-last-route-v1" in names and exact(value.get("route")):
                return _REMOVED
        return scrub(value)

    return clean


def _without_removed(pairs) -> dict:
    return {key: value for key, value in pairs if value is not _REMOVED}


def _global_state_files(home: Path, include_backups: bool = False) -> List[Path]:
    """Desktop 的活动 JSON 状态文件；purge 另可检查和改写备份。"""
    suffixes = ("", ".bak") if include_backups else ("",)
    return [
        path for path in (
            home / f"{dot}codex-global-state.json{suffix}"
            for suffix in suffixes for dot in ("", ".")
        ) if os.path.lexists(path) and (
            not path.name.endswith(".bak") or path.is_file()
        )
    ]


def _parse_global_state(raw: bytes, path: Path):
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"invalid global state JSON: {path}") from exc


def _read_global_state(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"cannot read global state file {path}: {exc}") from exc


def _global_settings_statements(conn, ids: List[str], remaining=None) -> list:
    """settings 行可能属于一个线程，也可能在一个 JSON 值里存有多个线程的状态。"""
    if not _table_exists(conn, "settings"):
        return []
    clean = _state_scrubber(ids, remaining)
    statements = []
    for scope, key, raw in conn.execute("SELECT scope, key, value FROM settings"):
        if not isinstance(key, str):
            continue
        cleaned = clean(key, None)
        if cleaned is not _REMOVED:
            if not isinstance(raw, str) or not any(sid in raw for sid in ids):
                continue
            try:
                value = json.loads(raw)
            except ValueError as exc:
                if remaining is None:  # 清理时跳过坏行，别让整个 purge 停在半路；复查时会报告
                    continue
                raise RuntimeError(f"invalid JSON in .codex-global-state.sqlite settings: {key}") from exc
            cleaned = clean(key, value)
            if cleaned == value:
                continue
        statements.append(_settings_statement(scope, key, raw, cleaned))
    return statements


def _settings_statement(scope, key, raw, cleaned) -> tuple:
    """改写或删除一行 settings；用旧值限定，保留读和写之间 Desktop 写入的新状态。"""
    row = (scope, key, raw)
    where = " WHERE scope IS ? AND key IS ? AND value IS ?"
    if cleaned is _REMOVED:
        return "DELETE FROM settings" + where, row
    return "UPDATE settings SET value=?" + where, (json.dumps(cleaned, ensure_ascii=False), *row)


def _ro(db: Path):
    """清理前只读探测。快照要求没有其他持有者，无法确认就跳过清理。"""
    if not db.is_file():
        return None
    home = codex_home()
    if home in db.parents and not _store_inside_home(db, home):
        return None
    try:
        return _connect_ro(db, attempts=1, require_idle=True)
    except sqlite3.Error:
        return None


def _rollout_metadata(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            record = json.loads(fh.readline())
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return {}
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else {}


def _rollout_cwd(path: Path) -> str:
    cwd = _rollout_metadata(path).get("cwd")
    return cwd if isinstance(cwd, str) else ""


def _rollout_stamp(path: Path) -> tuple:
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _checked_rollout_cwd(path: Path, heads: dict) -> str:
    """仅在本轮清理内复用未变文件的首行。替换、改写或追加后必须重读。"""
    stamp = _rollout_stamp(path)
    cached = heads.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    cwd = _rollout_cwd(path)
    if stamp != _rollout_stamp(path):
        raise OSError(f"rollout changed while reading: {path}")
    if cwd:
        heads[path] = stamp, cwd
    return cwd


def _rollouts(home: Path) -> List[Path]:
    """磁盘上全部 rollout，含压缩过的。有目录读不了就抛 OSError：漏掉的会话会被当成已经不在。

    ``Path.rglob`` 会静默跳过读不了的目录和指向目录的符号链接，这里都不能跳。
    """
    def scan_error(exc):
        if not isinstance(exc, FileNotFoundError) or os.path.islink(exc.filename):
            raise exc

    found = []
    seen = set()
    for base in (home / "sessions", home / "archived_sessions"):
        for directory, dirs, files in os.walk(base, onerror=scan_error, followlinks=True):
            # os.walk 把失效的目录软链接放进 ``files``，而不会调用 onerror。
            # 它代表的会话目录可能只是暂时离线，不能把其余数据当成完整真相源。
            for name in (*dirs, *files):
                link = Path(directory) / name
                if link.is_symlink() and not link.exists():
                    raise OSError(f"broken rollout directory link: {link}")
            real = os.path.realpath(directory)
            if real in seen:  # 链接成环，或两处指向同一个目录
                dirs[:] = []
                continue
            seen.add(real)
            found.extend(
                Path(directory) / name for name in files
                if name.startswith("rollout-")
            )
    return found


def _prune_empty_parents(path: Path, stop: Path) -> None:
    """删完叶子后顺手把空掉的 MM / YYYY 一并收走，止步于 stop。"""
    parent = path.parent
    while parent != stop and stop in parent.parents:
        try:
            if any(parent.iterdir()):
                return
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent
