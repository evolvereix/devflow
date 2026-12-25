"""set-provider（改写 thread 持久化的 model_provider）与 profile 推断。

根因（2026-09-05 本机实测，codex-cli 0.153.4）：thread 的 provider 名持久化在
state_5.sqlite 的 threads.model_provider（真相源），并镜像到 Desktop 对话列表
缓存 local_thread_catalog.model_provider 与 rollout 首行 session_meta。
CLI 的 ``resume -c model_provider=...`` / ``--profile`` 只影响那一次会话，但会把
该次用的 provider **写回**真相源；ChatGPT Desktop 恢复 thread 时没有 override
入口，只能拿真相源里的名字去主 config.toml 解析——名字只在某个
<profile>.config.toml 里定义时，Desktop 就报 "Model provider `X` not found"。
set-provider 就是把这三处一起改掉。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import (
    Dict,
    Iterable,
    List,
    Optional,
)

from _vendor import tomli

from .. import safety
from ..model import (
    SessionInfo,
    children_map as _children_map,
    expand_descendants as _expand_descendants,
    inside,
    rewrite_file,
)
from ..sqlite_util import (
    column_exists as _column_exists,
    connect_readonly_retry as _connect_ro,
    placeholders as _placeholders,
    table_exists as _table_exists,
)

from ._common import (
    APP_NAME,
    _apply,
    _catalog_dbs,
    _find_rollout,
    _refuse_broken_stores,
    codex_home,
)
from ._discover import _spawn_graph

BUILTIN_PROVIDERS = ("openai", "ollama", "lmstudio")


DEFAULT_PROVIDER = "openai"


_PROFILE_SUFFIX = ".config.toml"


def _running_profiles(home: Path, sessions: List[SessionInfo]) -> dict:
    lock_dir = home / "thread-writer-locks"
    locks = {str(lock_dir / f"{info.session_id}.lock"): info.session_id for info in sessions}
    if not lock_dir.is_dir():
        return {}
    owners = {}
    if sys.platform == "linux":
        try:
            owners = safety.linux_file_holders(Path(path) for path in locks)
        except OSError as exc:
            raise RuntimeError(f"cannot inspect Codex writer locks: {exc}") from exc
    elif shutil.which("lsof"):
        listing = subprocess.run(
            ["lsof", "-nP", "-a", "-c", "/^codex$/", "-Fpn", "+d", str(lock_dir)],
            capture_output=True, text=True,
        )
        pid = None
        for line in listing.stdout.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                pid = int(line[1:])
            elif pid is not None and line.startswith("n") and line[1:] in locks:
                owners.setdefault(Path(line[1:]), set()).add(pid)
    profiles = {}
    for path, pids in owners.items():
        for pid in sorted(pids):
            match = re.match(
                r"^(?:\S*/)?codex\s+(?:resume\s+)?(?:-p\s+|--profile(?:=|\s+))([\w.-]+)(?:\s|$)",
                safety.command_line(pid),
            )
            if match:
                profiles[locks[str(path)]] = match.group(1)
                break
    return profiles


def resolve_list_profiles(sessions: List[SessionInfo]) -> None:
    if not sessions:
        return
    home = codex_home()
    running = _running_profiles(home, sessions)
    for session in sessions:
        session.running_profile = running.get(session.session_id)
    base_config = home / "config.toml"
    base_provider = "openai"
    candidates = {}
    try:
        if base_config.is_file():
            with base_config.open("rb") as source:
                base_provider = tomli.load(source).get("model_provider", base_provider)
        for path in home.glob(f"*{_PROFILE_SUFFIX}"):
            with path.open("rb") as source:
                provider = tomli.load(source).get("model_provider", base_provider)
            if isinstance(provider, str) and provider != base_provider:
                candidates.setdefault(provider, []).append(path.name[:-len(_PROFILE_SUFFIX)])
    except (OSError, ValueError):
        return
    for session in sessions:
        matches = candidates.get(session.model_provider, [])
        if not session.running_profile and len(matches) == 1:
            session.inferred_profile = matches[0]


def _providers_in(config: Path) -> List[str]:
    """读取 model_providers 的直接子键；嵌套表不另算 provider。"""
    if not config.is_file():
        return []
    try:
        with config.open("rb") as source:
            providers = tomli.load(source).get("model_providers", {})
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read provider TOML configuration {config}: {exc}") from exc
    if not isinstance(providers, dict) or any(
        not isinstance(value, dict) for value in providers.values()
    ):
        raise RuntimeError(f"invalid model_providers table in {config}")
    return list(providers)


def known_providers(home: Optional[Path] = None) -> dict:
    """provider 名 → 定义来源列表：``builtin`` / ``config``（主 config.toml）/ profile 名。

    profile 即 ``$CODEX_HOME/<name>.config.toml``（``codex --profile <name>`` 叠加的那份）。
    """
    home = home or codex_home()
    sources = {name: ["builtin"] for name in BUILTIN_PROVIDERS}
    for name in _providers_in(home / "config.toml"):
        sources.setdefault(name, []).append("config")
    for path in sorted(home.glob(f"*{_PROFILE_SUFFIX}")):
        profile = path.name[: -len(_PROFILE_SUFFIX)]
        for name in _providers_in(path):
            sources.setdefault(name, []).append(profile)
    return sources


def suggest_provider(current: str) -> Optional[str]:
    """给 list 页脚建议迁移目标：current 是匹配会话共同的 provider。

    非默认服务商建议切回 openai；已是 openai 时只提示唯一且能自动解析的自定义服务商。
    """
    if current != DEFAULT_PROVIDER:
        return DEFAULT_PROVIDER
    try:
        sources = known_providers()
    except RuntimeError:
        return None
    alternatives = [
        name for name, locations in sources.items()
        if "builtin" not in locations and ("config" in locations or len(locations) == 1)
    ]
    return alternatives[0] if len(alternatives) == 1 else None


def _describe_known(sources: dict) -> str:
    return ", ".join(f"{name} ({'/'.join(where)})" for name, where in sorted(sources.items()))


def resolve_provider(provider: str, profile: Optional[str] = None, home: Optional[Path] = None) -> str:
    """校验 provider 名可解析，返回解析来源（``builtin`` / ``config`` / profile 名）。

    不传 profile 时从定义处推断：主 config 能解析就不需要 profile；只在一个
    profile 里定义就用那个；多个 profile 都定义则要求显式 ``--profile``。
    """
    home = home or codex_home()
    sources = known_providers(home)
    if profile is not None:
        profile_file = home / f"{profile}{_PROFILE_SUFFIX}"
        if not profile_file.is_file():
            raise RuntimeError(f"profile {profile} not found: {profile_file}")
        where = sources.get(provider, [])
        if profile in where:
            return profile
        if "builtin" in where or "config" in where:
            return "builtin" if "builtin" in where else "config"
        defined = ", ".join(_providers_in(profile_file)) or "none"
        raise RuntimeError(
            f"provider {provider} is not defined in profile {profile} "
            f"(that profile defines: {defined}); known providers: {_describe_known(sources)}"
        )
    where = sources.get(provider)
    if not where:
        raise RuntimeError(
            f"unknown model provider: {provider}; known providers: {_describe_known(sources)}"
        )
    if "builtin" in where:
        return "builtin"
    if "config" in where:
        return "config"
    if len(where) == 1:
        return where[0]
    raise RuntimeError(
        f"provider {provider} is defined in several profiles ({', '.join(where)}); pass --provider-profile"
    )


def _thread_rows(state_db: Path, ids: List[str]) -> dict:
    """threads 行的当前值：id → {model_provider, model, rollout_path}（列缺失记 None）。"""
    rows = {}
    if not state_db.is_file():
        return rows
    conn = _connect_ro(state_db)
    try:
        if not _table_exists(conn, "threads"):
            return rows
        for row in conn.execute(f"SELECT * FROM threads WHERE id IN ({_placeholders(ids)})", ids):
            keys = row.keys()
            rows[row["id"]] = {
                "model_provider": row["model_provider"] if "model_provider" in keys else None,
                "model": row["model"] if "model" in keys else None,
                "rollout_path": row["rollout_path"] if "rollout_path" in keys else None,
            }
    finally:
        conn.close()
    return rows


def _new_rollout_head(head: bytes, provider: str, model: Optional[str]) -> tuple:
    """rollout 首行 session_meta 换上新 provider（有 model 键且传了 model 时一并改）。

    返回 (新的首行, 改之前的 provider 和已有的 model)；不用改时首行原样返回。
    """
    record = json.loads(head)
    payload = record["payload"]
    before = {"model_provider": payload.get("model_provider") or ""}
    if "model" in payload:
        before["model"] = payload["model"]
    if before["model_provider"] == provider and not (model and before.get("model", model) != model):
        return head, before
    payload["model_provider"] = provider
    if model and "model" in payload:
        payload["model"] = model
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), before


def _rollout_head(path: Path) -> bytes:
    with path.open("rb") as fh:
        return fh.readline().rstrip(b"\n")


def _swap_rollout_head(path: Path, old: bytes, new: bytes) -> bool:
    """首行仍是 ``old`` 才换成 ``new``，其余行字节原样保留；返回有没有换。"""
    def swapped(raw: bytes) -> Optional[bytes]:
        head, sep, rest = raw.partition(b"\n")
        return new + sep + rest if head == old else None

    return rewrite_file(path, swapped)


def _restore_rollout_head(path: Path, written: bytes, original: bytes) -> None:
    """只撤回自己写的首行；别人在此期间改过就保留别人的。"""
    if not _swap_rollout_head(path, written, original) and not path.is_file():
        raise RuntimeError("the file was moved or deleted meanwhile")


def _cells(db: Path, table: str, id_column: str, ids: List[str], columns: Iterable[str]) -> List[tuple]:
    """这些 thread 的行里要改的每一格：(thread id, 定位这一行的 {列: 值}, 列名, 当前值)。

    同一个 thread 在目录库里可以有几行、各有各的值，所以用 rowid 逐行定位；没有 rowid
    的表用主键。表或列不存在时没有可改的格。
    """
    if not db.is_file():
        return []
    conn = _connect_ro(db)
    try:
        columns = [name for name in columns if _column_exists(conn, table, name)]
        if not columns:
            return []
        try:
            conn.execute(f"SELECT rowid FROM {table} LIMIT 0")
            keys = ["rowid"]
        except sqlite3.OperationalError as exc:
            if "no such column" not in str(exc):
                raise
            keys = [row["name"] for row in conn.execute(f"PRAGMA table_info('{table}')") if row["pk"]]
        return [
            (row[0], dict(zip(keys, row[1:])), name, row[1 + len(keys) + index])
            for row in conn.execute(
                f"SELECT {', '.join([id_column, *keys, *columns])} FROM {table} "
                f"WHERE {id_column} IN ({_placeholders(ids)})", ids,
            )
            for index, name in enumerate(columns)
        ]
    finally:
        conn.close()


def _cells_match(cells: List[tuple], actual: List[tuple], values: Optional[dict] = None) -> bool:
    """按行定位信息比较迁移前后的单元格，不能把缺失的行当成成功。"""
    def shape(rows, use_new):
        return sorted(
            (sid, repr(sorted(key.items())), column, values[column] if use_new else old)
            for sid, key, column, old in rows
        )
    return shape(cells, values is not None) == shape(actual, False)


def _swap_statements(table: str, id_column: str, cells: List[tuple], values: dict, undo: bool = False) -> list:
    """把 ``cells`` 改成 ``values`` 的语句；``undo`` 时反过来恢复旧值。

    每条都用「改之前应有的值」限定：别人在此期间改过的格不匹配，也就不会被覆盖。
    """
    statements = []
    for sid, key, column, old in cells:
        new = values[column]
        if old == new:
            continue
        expected, target = (new, old) if undo else (old, new)
        located = "".join(f" AND {name} IS ?" for name in key)
        statements.append((
            f"UPDATE {table} SET {column}=? WHERE {id_column} IS ?{located} AND {column} IS ?",
            (target, sid, *key.values(), expected),
        ))
    return statements


def _restore_cells(db: Path, table: str, id_column: str, cells: List[tuple], values: dict) -> None:
    _apply(db, _swap_statements(table, id_column, cells, values, undo=True), vacuum=False)


def _roll_back(undo: List[tuple]) -> List[str]:
    """逆序执行 (说明, 回调)；返回没能恢复的项，不让某一项失败挡住其余项。"""
    failed = []
    for label, action in reversed(undo):
        try:
            action()
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            failed.append(f"{label}: {exc}")
    return failed


def _rollout_targets(home: Path, ids: List[str], rows: dict) -> Dict[str, Optional[Path]]:
    """每个 thread 当前的 rollout 文件；库里记的路径不在了就按 id 找。"""
    targets: Dict[str, Optional[Path]] = {}
    for sid in ids:
        recorded = rows.get(sid, {}).get("rollout_path")
        rollout = Path(recorded) if recorded else None
        if rollout is None or not rollout.is_file():
            rollout = _find_rollout(home, sid)
        targets[sid] = rollout
    return targets


def _in_session_store(home: Path, path: Path) -> bool:
    """rollout 是否真的在 CODEX_HOME 的会话目录里。

    用户把日期目录链接到别的磁盘时仍算在里面；文件自己是指向外面的链接就不算。
    """
    bases = (home / "sessions", home / "archived_sessions")
    direct = ".." not in path.parts and not path.is_symlink() and any(base in path.parents for base in bases)
    return direct or any(inside(Path(os.path.realpath(path)), base) for base in bases)


def _validate_rollout_targets(home: Path, targets: Dict[str, Optional[Path]]) -> None:
    """在任何写入前验证所有要改写的 rollout：位置在会话目录里，首行属于这个 thread。"""
    for sid, path in targets.items():
        if path is None or not path.is_file():
            continue
        if not _in_session_store(home, path):
            raise RuntimeError(
                f"rollout of thread {sid} is outside {home / 'sessions'}: {path}; nothing was changed"
            )
        try:
            record = json.loads(_rollout_head(path))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError(f"invalid rollout header for thread {sid}: {path}") from exc
        if (
            not isinstance(record, dict) or record.get("type") != "session_meta"
            or not isinstance(record.get("payload"), dict)
        ):
            raise RuntimeError(f"rollout header is not session_meta for thread {sid}: {path}")
        recorded_id = record["payload"].get("id")
        if recorded_id and recorded_id != sid:
            raise RuntimeError(f"rollout header id mismatch for thread {sid}: {path}")


def set_provider(
    ids: List[str],
    provider: str = DEFAULT_PROVIDER,
    profile: Optional[str] = None,
    model: Optional[str] = None,
    force: bool = False,
    note=print,
) -> int:
    """把 thread 持久化的 provider 改成 ``provider``（可选同时改 model）；返回退出码。

    三处一起改：threads 真相源、Desktop 列表缓存镜像、rollout 首行。ChatGPT 运行中
    默认拒绝（app-server 内存态会把旧值写回）；force=True 走 quit → 改 → reopen。
    任何一处写入失败都把已改的恢复原值再报错，不留下三处不一致的 thread。
    """
    home = codex_home()
    state_db = home / "state_5.sqlite"
    catalog_dbs = _catalog_dbs(home)
    _refuse_broken_stores([state_db, *catalog_dbs])

    source = resolve_provider(provider, profile=profile, home=home)
    note(f"provider={provider} resolved_by={source}" + (f" model={model}" if model else ""))
    if source not in ("builtin", "config"):
        note(
            f"warning: provider {provider} is only defined in profile {source}; "
            f"ChatGPT Desktop and plain `codex resume` resolve config.toml and will not "
            f"open these threads — use `codex --profile {source} resume <id>`"
        )

    requested = list(dict.fromkeys(ids))
    before = _thread_rows(state_db, requested)
    missing = [sid for sid in requested if sid not in before and _find_rollout(home, sid) is None]
    if missing:
        raise RuntimeError(f"thread not found in codex store: {', '.join(missing)}")

    parents, _nested = _spawn_graph(home, strict=False)
    extra_subagents = sorted(_expand_descendants(_children_map(parents), requested) - set(requested))
    if extra_subagents:
        existing_rows = _thread_rows(state_db, extra_subagents)
        extra_subagents = [
            sid for sid in extra_subagents
            if sid in existing_rows or _find_rollout(home, sid) is not None
        ]
    ids = requested + extra_subagents
    if extra_subagents:
        note(f"subagents: +{len(extra_subagents)} spawned thread(s) included with parent(s)")
        before = _thread_rows(state_db, ids)

    planned = _rollout_targets(home, ids, before)
    _validate_rollout_targets(home, planned)

    db_holders = [
        pid for pid in safety.find_holders([state_db, *catalog_dbs]) if pid != os.getpid()
    ]
    for pid in db_holders:
        parent = safety.parent_app(pid)
        note(
            f"warning: codex thread stores are open by pid={pid}"
            + (f" (spawned by {parent})" if parent else "")
            + f" command={safety.describe_pid(pid)}"
            + " — it may write the old provider back when it saves the thread"
        )

    is_real_home = home == Path.home() / ".codex"
    app_was_running = is_real_home and safety.app_running(APP_NAME)
    if app_was_running and not force:
        raise RuntimeError(f"{APP_NAME} is running; close it first or add --force")
    # 退出的 App 登记在 stack 上：离开 with 时（含抛错）重新打开
    with ExitStack() as stack:
        quit_app = is_real_home and safety.quit_apps({APP_NAME}, force, "--force", stack, note, set())
        if quit_app:
            # App 退出时可能刷出新的 subagent，退出后重新展开一次
            parents2, _ = _spawn_graph(home, strict=True)
            new_subs = sorted(_expand_descendants(_children_map(parents2), requested) - set(ids))
            if new_subs:
                existing_rows = _thread_rows(state_db, new_subs)
                new_subs = [
                    sid for sid in new_subs
                    if sid in existing_rows or _find_rollout(home, sid) is not None
                ]
            if new_subs:
                ids = ids + new_subs
                for sid in new_subs:
                    planned.setdefault(sid, None)
                note(f"subagents: +{len(new_subs)} additional spawned thread(s) flushed on {APP_NAME} quit")

        # App 退出时可能写过库、归档过 rollout：改之前的值和文件位置都以现在读到的为准
        before = _thread_rows(state_db, ids)
        rollout_targets = _rollout_targets(home, ids, before)
        lost = [sid for sid in ids if planned[sid] is not None and rollout_targets[sid] is None]
        if lost:
            raise RuntimeError(f"rollout disappeared for thread(s) {', '.join(lost)}; nothing was changed")
        _validate_rollout_targets(home, rollout_targets)

        # 替换 rollout 会让仍打开的写入句柄指向旧文件。必须在 App 退出后确认
        # 目标日志无人持有，--force 只负责退出 ChatGPT，不绕过此检查。
        rollout_paths = [path for path in rollout_targets.values() if path is not None]
        rollout_holders = safety.find_holders(rollout_paths)
        if rollout_holders:
            raise RuntimeError(
                "target rollout is open by pid(s)=" + ",".join(map(str, rollout_holders))
                + "; close the owning session/app before set-provider"
            )

        # 先读取全部数据库；损坏的旧目录库不能在主库已提交后才发现。
        values = {"model_provider": provider}
        if model:
            values["model"] = model
        stores = [(state_db, "threads", "id", values)]
        stores += [(db, "local_thread_catalog", "thread_id", {"model_provider": provider}) for db in catalog_dbs]
        planned_cells = [_cells(db, table, column, ids, new) for db, table, column, new in stores]
        catalog_before: Dict[str, List[str]] = {}
        for cells in planned_cells[1:]:
            for sid, _key, _column, old in cells:
                catalog_before.setdefault(sid, []).append(old or "")

        # 目录库读取期间可能发生归档、移动 rollout 或删除目标行。所有计划都要在
        # 第一次写入前再核对一次，避免只更新数据库而留下旧的转录首行。
        current_rows = _thread_rows(state_db, ids)
        missing_rows = [sid for sid in before if sid not in current_rows]
        if missing_rows:
            raise RuntimeError(
                f"thread row disappeared before migration: {', '.join(missing_rows)}"
            )
        for sid, rollout in rollout_targets.items():
            if rollout is not None and not rollout.is_file():
                raise RuntimeError(f"rollout disappeared before migration: {rollout}")
        for (db, table, column, new), cells in zip(stores, planned_cells):
            if cells and not _cells_match(cells, _cells(db, table, column, ids, new)):
                raise RuntimeError(f"{db} changed while preparing set-provider")

        # 先改没有事务的 rollout，再改数据库。每一步先登记怎么恢复再动手：
        # 数据库可能提交之后才报错（WAL 回写失败）
        undo: List[tuple] = []
        metas: Dict[str, Optional[dict]] = {}
        try:
            for sid in ids:
                rollout = rollout_targets[sid]
                if rollout is None:
                    continue
                if not rollout.is_file():
                    raise RuntimeError(f"rollout disappeared before migration: {rollout}")
                head = _rollout_head(rollout)
                new_head, metas[sid] = _new_rollout_head(head, provider, model)
                if new_head == head:
                    continue
                undo.append((str(rollout), partial(_restore_rollout_head, rollout, new_head, head)))
                if not _swap_rollout_head(rollout, head, new_head):
                    raise RuntimeError(f"{rollout} was changed by another process")
            for (db, table, column, new), cells in zip(stores, planned_cells):
                statements = _swap_statements(table, column, cells, new)
                if not statements:
                    continue
                undo.append((str(db), partial(_restore_cells, db, table, column, cells, new)))
                _apply(db, statements, vacuum=False)
                if not _cells_match(cells, _cells(db, table, column, ids, new), new):
                    raise RuntimeError(f"{db} was changed by another process")
        except BaseException as exc:
            failed = _roll_back(undo)
            if failed:
                raise RuntimeError(
                    f"set-provider failed: {exc}; could not restore: {'; '.join(failed)}"
                    " — rerun set-provider for the same ids to make them consistent"
                ) from exc
            if isinstance(exc, (OSError, RuntimeError, sqlite3.Error)):
                raise RuntimeError(f"set-provider failed, no thread was changed: {exc}") from exc
            raise

        changed = 0
        untouched: List[str] = []
        for sid in ids:
            row = before.get(sid, {})
            meta_before = metas.get(sid)
            parts = []
            touched = False
            if sid in before and row.get("model_provider") is not None:
                parts.append(f"state {_arrow(row['model_provider'], provider)}")
                touched |= row["model_provider"] != provider
            if sid in catalog_before:
                parts.append("catalog " + ", ".join(
                    _arrow(old, provider) for old in dict.fromkeys(catalog_before[sid])
                ))
                touched |= any(old != provider for old in catalog_before[sid])
            if meta_before is not None:
                parts.append(f"rollout {_arrow(meta_before['model_provider'], provider)}")
                touched |= meta_before["model_provider"] != provider
                if model and "model" in meta_before:
                    parts.append(f"rollout model {_arrow(meta_before['model'], model)}")
                    touched |= meta_before["model"] != model
            if model and row.get("model") is not None:
                parts.append(f"model {_arrow(row['model'], model)}")
                touched |= row["model"] != model
            if not parts:
                untouched.append(sid)
            elif touched:
                changed += 1
            note(f"{sid}: " + (" · ".join(parts) if parts else "no provider field found"))
    if untouched:
        note(
            f"result: NOTHING CHANGED — no provider field found for {len(untouched)} thread(s)"
            " (neither threads row, catalog row nor rollout session_meta carries one)"
        )
        return 2
    already = len(ids) - changed
    if changed == 0:
        note(f"result: OK — {len(ids)} thread(s) already on provider {provider}; nothing changed")
    else:
        note(
            f"result: OK — {changed} thread(s) updated (provider={provider})"
            + (f", {already} already there" if already else "")
            + (f" (model set to {model})" if model else "")
            + (f"; {APP_NAME} was relaunched" if app_was_running else "")
        )
    return 0


def _arrow(old, new) -> str:
    old = old or "(empty)"
    return f"{old} (unchanged)" if old == new else f"{old} → {new}"
