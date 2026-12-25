"""Desktop「无项目对话」的工作目录（~/Documents/Codex）与 trust 条目清理。

开着 hotkey-window-projectless-default-enabled 时，不选项目直接开对话，App 会给
该对话建 ``<root>/<YYYY-MM-DD>/<slug>/``（内含 outputs/ work/）当 thread 的 cwd。
对话删掉后 App 不回收，留下三样死物：目录本体、global-state 里的两个
projectless 键、config.toml 里的 trust 条目。

**目录的归属者就是那个对话**：对话没了，目录连同里面的产出一起删。
两条路径各自触发同一套清理：
- ``purge``：删的是指定 thread，其 cwd 落在这个精确形状里就顺手连锅端；
- ``gc``：扫的是「主人已不在」的目录，判定全部 fail-closed（活口读不出就整条跳过）。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import (
    Dict,
    Iterable,
    List,
    Optional,
)


from ..model import (
    is_uuid,
    remove_tree,
    rewrite_file,
)
from ..sqlite_util import (
    connect_readonly_retry as _connect_ro,
    placeholders as _placeholders,
    table_exists as _table_exists,
)

from ._common import (
    _find_rollout,
    _global_state_files,
    _parse_global_state,
    _refuse_broken_stores,
    _ro,
    _rollout_cwd,
    config_file,
    projectless_root,
)
from ._discover import (
    _UNKNOWN_THREADS,
    _cloud_list_status,
    _live_thread_state,
    _path_and_parents,
)

# 日期目录只认 YYYY-MM-DD；root 下手动放的别的目录不是 App 建的，不归本规则管
_PROJECTLESS_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# 收日期目录时 .DS_Store 不算内容；它是 Finder 的副产品，不是用户产出
_PROJECTLESS_NOISE = {".DS_Store"}


_PROJECTLESS_STATE_DIRS = "thread-projectless-output-directories"


_PROJECTLESS_STATE_IDS = "projectless-thread-ids"


_TRUST_HEADER_RE = re.compile(r'^\[projects\."(.+)"\]$')


_TRUST_LEVEL_RE = re.compile(r"^trust_level\s*=")


_PRIVACY_HINT = (
    "warning: cannot read ~/Documents/Codex (grant the terminal access to "
    "Documents in System Settings › Privacy & Security)"
)


def _projectless_shape(root: Optional[Path], target: str) -> Optional[Path]:
    """``target`` 是不是 ``<root>/<YYYY-MM-DD>/<slug>`` 这个精确形状？是则返回它。

    唯一的准入判据，`purge` 与 `gc` 共用：必须是 root 下**恰好两层**、且第一层
    是日期名。root 本身、只有一层、深于两层、日期层名字不对——统统返回 None。
    真实项目目录（``~/work/foo``）当然也不匹配：只有 App 自己建的工作目录才会
    长成这样，别的 cwd 一律不碰。
    """
    if root is None or not target:
        return None
    try:
        parts = Path(target).relative_to(root).parts
    except ValueError:
        return None
    # ``Path`` 不折叠 ``..``：``<root>/<日期>/..`` 也恰好两层，指向的却是 root 自己
    if len(parts) != 2 or ".." in parts or not _PROJECTLESS_DATE_RE.match(parts[0]):
        return None
    return root / parts[0] / parts[1]


def _owned_by_root(workdir: Path, root: Path) -> bool:
    """工作目录真的在 root 里面：自己和日期目录都不是指向别处的符号链接。"""
    return (
        workdir.is_dir() and not workdir.is_symlink() and not workdir.parent.is_symlink()
        and workdir.resolve().parent.parent == root.resolve()
    )


def _projectless_workdirs(root: Path, protected: set) -> List[Path]:
    """``<root>/<日期>/<slug>/`` 里不归任何活 thread 的工作目录。

    ``protected`` 是活 thread 在用的目录，连同它们的全部上级目录（见 ``_used_paths``）。
    目录**非空也照删**：里面的产出是那个对话的产出，对话已经不在了。
    """
    found = []
    for date_dir in sorted(root.iterdir()):
        if not date_dir.is_dir() or date_dir.is_symlink():
            continue
        if not _PROJECTLESS_DATE_RE.match(date_dir.name):
            continue
        for slug in sorted(date_dir.iterdir()):
            if not slug.is_dir() or slug.is_symlink():
                continue
            if str(slug) in protected or str(slug.resolve()) in protected:
                continue
            found.append(slug)
    return found


def _prune_projectless_date(path: Path, root: Path) -> None:
    """slug 删完后，若 ``<日期>/`` 只剩 .DS_Store 或彻底空了，一并收走；root 永不删。"""
    parent = path.parent
    if parent == root or parent.parent != root:
        return
    try:
        entries = list(parent.iterdir())
    except OSError:
        return
    if any(entry.name not in _PROJECTLESS_NOISE for entry in entries):
        return
    for entry in entries:
        try:
            entry.unlink()
        except OSError:
            return
    try:
        parent.rmdir()
    except OSError:
        pass


def _projectless_state(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _projectless_settings(conn) -> List[tuple]:
    """SQLite settings 里的 projectless 引用：``(scope, key, 原文, {键名: 值})``。

    新版 Desktop 只写这里，键名带前后缀（``electron-owner-value:<键名>:<hash>``）；
    最后一项与 JSON 文件同形，解析不了的值记 None。
    """
    if not _table_exists(conn, "settings"):
        return []
    found = []
    for scope, key, raw in conn.execute("SELECT scope, key, value FROM settings"):
        for name in (_PROJECTLESS_STATE_DIRS, _PROJECTLESS_STATE_IDS):
            if isinstance(key, str) and name in key.split(":"):
                try:
                    value = json.loads(raw)
                except (TypeError, ValueError):
                    value = None
                found.append((scope, key, raw, {name: value}))
    return found


def _projectless_outputs(home: Path) -> List[tuple]:
    """登记过的 ``(thread id, outputs 目录)``，JSON 和 SQLite 两处都看。

    有一处读不出、或形状看不懂就抛 RuntimeError：不知道登记了谁，就不能说目录没人用。
    """
    sources = []
    # 新旧 Desktop 版本使用不同的文件名。只看 canonical 的点文件会漏掉旧版
    # 状态里仍然有效的输出目录，从而把另一条活会话的产出当成无主目录删除。
    for state_file in _global_state_files(home):
        sources.append((state_file, _projectless_state(state_file)))
    db = home / ".codex-global-state.sqlite"
    if os.path.lexists(db):
        _refuse_broken_stores([db])
        try:
            conn = _connect_ro(db)
            try:
                sources.extend((db, data) for *_row, data in _projectless_settings(conn))
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise RuntimeError(f"cannot read {db}: {exc}") from exc
    outputs = []
    for source, data in sources:
        dirs = data.get(_PROJECTLESS_STATE_DIRS, {}) if data is not None else None
        if not isinstance(dirs, dict) or not all(isinstance(path, (str, type(None))) for path in dirs.values()):
            raise RuntimeError(f"cannot read the projectless output directories in {source}")
        outputs.extend((tid, path) for tid, path in dirs.items() if path)
    return outputs


def _cloud_ids(home: Path) -> set:
    """已知的 ChatGPT 云端对话 id；它们在本机没有 thread，但不等于已经删掉。

    列表读不出来时抛 RuntimeError，不能当成没有云端对话。
    """
    status, ids = _cloud_list_status(home)
    if status == "unknown":
        raise RuntimeError(
            "cannot read the local ChatGPT chat list: it is not fully synced or cannot be read"
        )
    return ids


def _without_dead_refs(data: dict, live: set) -> tuple:
    """``(剔除死引用后的内容, 剔掉的 id)``；不像 thread id 的键和值保留。"""
    def dead(ref) -> bool:
        return isinstance(ref, str) and is_uuid(ref) and ref not in live

    data = dict(data)
    gone: List[str] = []
    dirs, ids = data.get(_PROJECTLESS_STATE_DIRS), data.get(_PROJECTLESS_STATE_IDS)
    if isinstance(dirs, dict):
        gone.extend(filter(dead, dirs))
        data[_PROJECTLESS_STATE_DIRS] = {key: path for key, path in dirs.items() if not dead(key)}
    if isinstance(ids, list):
        gone.extend(filter(dead, ids))
        data[_PROJECTLESS_STATE_IDS] = [ref for ref in ids if not dead(ref)]
    return data, gone


def _drop_projectless_refs(home: Path, path: Path) -> int:
    """就地剔除死引用，返回剔掉的条数。

    活口和文件都重读一遍：scan 之后新建的会话不能被当成死引用。先读文件再读活口，读到的
    引用才不会比活口新。
    """
    gone: List[str] = []

    def without_dead(raw: bytes) -> Optional[bytes]:
        gone.clear()
        data = _parse_global_state(raw, path)
        state = _live_thread_state(home)
        if state is None:
            raise RuntimeError(_UNKNOWN_THREADS)
        if not isinstance(data, dict):
            return None
        data, dead = _without_dead_refs(data, state[0] | _cloud_ids(home))
        gone.extend(dead)
        return json.dumps(data, ensure_ascii=False).encode() if dead else None

    rewrite_file(path, without_dead)
    return len(gone)


def _still_on_disk(target: str) -> bool:
    """路径是否还在。stat 报错（权限等）一律当「还在」——不确定就不删条目。"""
    try:
        return Path(target).exists()
    except OSError:
        return True


def _dead_trust_entries(config: Path, root: Path, doomed: set) -> List[str]:
    """config.toml 里指向 ``<root>/`` 下已不存在路径的 trust 条目。

    ``doomed`` 是本轮就要删掉的工作目录（删完它们就不存在了，同轮一起清）。
    纯文本判定：只认 ``[projects."<path>"]`` + 紧随其后的 ``trust_level = ...``
    这一种精确形态，别的写法一律不动，也绝不碰 ``<root>/`` 之外的条目。
    """
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    prefix = str(root).rstrip("/") + "/"
    dead = []
    for index, line in enumerate(lines):
        match = _TRUST_HEADER_RE.match(line.strip())
        if not match:
            continue
        target = match.group(1)
        if not target.startswith(prefix):
            continue
        if target not in doomed and _still_on_disk(target):
            continue
        if index + 1 >= len(lines) or not _TRUST_LEVEL_RE.match(lines[index + 1].strip()):
            continue
        dead.append(target)
    return dead


def _drop_missing_trust_entries(config: Path, targets: set) -> int:
    """gc 用：执行时再核对一次路径，本轮没删掉的目录保留它的 trust 条目。"""
    missing = {target for target in targets if not _still_on_disk(target)}
    if missing:
        _drop_trust_entries(config, missing)
    return len(missing)


def _drop_trust_entries(config: Path, targets: set) -> None:
    """删掉表头 + trust_level 行 + 其后的一个空行，其余字节原样保留。"""
    def without_targets(raw: bytes) -> Optional[bytes]:
        try:
            lines = raw.decode("utf-8").splitlines(True)
        except UnicodeDecodeError:
            return None
        kept = []
        index = 0
        while index < len(lines):
            match = _TRUST_HEADER_RE.match(lines[index].strip())
            if (
                match
                and match.group(1) in targets
                and index + 1 < len(lines)
                and _TRUST_LEVEL_RE.match(lines[index + 1].strip())
            ):
                index += 2
                if index < len(lines) and not lines[index].strip():
                    index += 1
                continue
            kept.append(lines[index])
            index += 1
        return "".join(kept).encode("utf-8")

    rewrite_file(config, without_targets)


def _thread_cwds(home: Path, ids: List[str]) -> List[str]:
    """这批 thread 的工作目录：``threads.cwd`` 优先，库里没有行的回落 rollout 首行。

    与 ``_live_thread_state`` 取的是同两处来源（那边要全集，这边只要指定的几个）。
    读不出就少一条——`purge` 宁可漏删一个目录，也不能靠猜删。
    """
    found: List[str] = []
    seen = set()
    db = home / "state_5.sqlite"
    conn = _ro(db) if db.is_file() else None
    if conn is not None:
        rows = []
        try:
            if _table_exists(conn, "threads"):
                rows = conn.execute(
                    f"SELECT id, cwd FROM threads WHERE id IN ({_placeholders(ids)})", ids
                ).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            conn.close()
        for row in rows:
            if row["cwd"]:
                seen.add(row["id"])
                found.append(row["cwd"])
    for sid in ids:
        if sid in seen:
            continue
        rollout = _find_rollout(home, sid)
        if rollout is None:
            continue
        cwd = _rollout_cwd(rollout)
        if cwd:
            found.append(cwd)
    return found


def _projectless_workdirs_for(home: Path, ids: List[str]) -> List[Path]:
    """这批 thread 里，cwd 恰好落在「无项目工作目录」形状上的那些目录（去重保序）。

    形状不匹配的 cwd（真实项目目录、root 本身、更深的子目录）一个都不返回——
    `purge` 只回收 App 替这个对话建的那个目录，绝不碰用户自己的工作区。
    """
    root = projectless_root()
    if root is None:
        return []
    found: List[Path] = []
    for cwd in _thread_cwds(home, ids):
        workdir = _projectless_shape(root, cwd)
        if workdir is None or workdir in found:
            continue
        try:
            if _owned_by_root(workdir, root):
                found.append(workdir)
        except (OSError, RuntimeError):
            continue
    return found


def _workdir_users(
    home: Path, purged: Iterable[str] = (), heads: Optional[dict] = None
) -> Dict[str, set]:
    """每个活 thread 在用的目录：cwd，加上 global-state 里登记的 outputs 目录。

    ``purged`` 是本轮要删的 thread，不算在内。只要有一个 thread 问不出它用着哪个目录，
    就抛 RuntimeError：那个目录可能正是要删的这个，不知道有没有人用就当作有人在用。
    """
    purged = set(purged)
    state = _live_thread_state(home, want_cwds=True, heads=heads, allow_empty=bool(purged))
    if state is None:
        raise RuntimeError(_UNKNOWN_THREADS)
    ids, cwds, unknown = state
    unknown -= purged
    if unknown:
        raise RuntimeError(
            f"cannot tell the working directory of {len(unknown)} codex thread(s), e.g. {min(unknown)}"
        )
    users = {tid: set(paths) for tid, paths in cwds.items() if tid not in purged}
    try:
        cloud_ids = _cloud_ids(home)
        cloud_unknown = False
    except RuntimeError:
        # 云端列表未知时，登记的目录按潜在主人保护，避免误删云端会话的产出。
        cloud_ids = set()
        cloud_unknown = True
    owners = (ids | cloud_ids) - purged
    for tid, path in _projectless_outputs(home):
        if tid in owners or (cloud_unknown and tid not in purged):
            users.setdefault(tid, set()).add(path)
    return users


def _used_paths(users: Dict[str, set]) -> set:
    """在用目录连同全部上级目录：工作目录的子目录有人用，工作目录就不能删。"""
    return {form for paths in users.values() for raw in paths for form in _path_and_parents(raw)}


def _workdir_unused(home: Path, root: Path, workdir: Path, heads: dict) -> bool:
    used = _used_paths(_workdir_users(home, heads=heads))
    return _owned_by_root(workdir, root) and used.isdisjoint((str(workdir), str(workdir.resolve())))


def _workdir_sharers(home: Path, workdirs: List[Path], purged: List[str]) -> Dict[Path, List[str]]:
    """每个候选工作目录，还有哪些**不在本轮 purge 里**的活 thread 在用。

    ChatGPT 桌面端派生的子线程（sub-agent、审批评估……）在 threads 表里各占一行、
    各有 id，cwd 直接继承父对话的目录。purge 掉其中一个子线程时，这个目录仍是
    父对话与其余兄弟线程的 cwd——删了，它们之后起 shell / hook 全是 ENOENT。
    cwd 或 outputs 在工作目录的子目录里（如 ``work/``）同样算在用。
    判断不全时抛 RuntimeError（见 ``_workdir_users``），调用方一个都不删。
    """
    if not workdirs:
        return {}
    sharers: Dict[Path, List[str]] = {}
    for tid, paths in sorted(_workdir_users(home, purged).items()):
        used = _used_paths({tid: paths})
        for workdir in workdirs:
            if str(workdir) in used or str(workdir.resolve()) in used:
                sharers.setdefault(workdir, []).append(tid)
    return sharers


def _note_kept_workdir(workdir: Path, others: Optional[List[str]], reason: str, note) -> None:
    if others:
        reason = f"still used by {len(others)} other thread(s): {', '.join(others)}"
    note(f"projectless_dir={workdir} kept — {reason}")


def _drop_projectless_workdirs(home: Path, workdirs: List[Path], purged: List[str], note=print) -> List[Path]:
    """删掉工作目录（连同产出）、空掉的日期目录，以及它在 config.toml 的 trust 条目。

    开始清理后可能又有会话接手，所以每个目录删除前重新确认没有别人在用。
    返回没删掉、也不能确定还有人用的目录；它们和仍有人用的目录的 trust 条目原样保留。
    """
    root = projectless_root()
    if not workdirs or root is None:
        return []
    failed: List[Path] = []
    doomed = set()
    for workdir in workdirs:
        try:
            others = _workdir_sharers(home, [workdir], purged).get(workdir)
        except RuntimeError as exc:
            _note_kept_workdir(workdir, None, str(exc), note)
            failed.append(workdir)
            continue
        if others:
            _note_kept_workdir(workdir, others, "", note)
            continue
        try:
            remove_tree(workdir, root)
        except OSError as exc:
            note(f"!! projectless_dir={workdir} not removed: {exc}")
            failed.append(workdir)
            continue
        doomed.add(str(workdir))
        _prune_projectless_date(workdir, root)
    config = config_file()
    if not config.is_file():
        return failed
    # 判定复用 gc 那条规则，但结果只取本轮删掉的这几条：purge 是定点清除，
    # 不顺手收走别的对话留下的死条目（那是 gc 的职责，报告口径也在那边）
    targets = {t for t in _dead_trust_entries(config, root, doomed) if t in doomed}
    if targets:
        _drop_trust_entries(config, targets)
    return failed
