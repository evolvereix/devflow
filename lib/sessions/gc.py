"""`session gc`：回收无主 / 过期的 session 衍生物。

`purge` 以 session id 为锚点清理；锚点消失后留下的衍生物（`session-env/<sid>/`、
无转录的 `projects/<slug>/<sid>/`、库里引用已删 thread 的行……）以及本来就不绑定
session 的时效性缓存，purge 覆盖不到。gc 补的就是这两块。

三档模型（分档即安全边界，改规则前先确认它落在哪档）：

**A 档 · 无主**——「主人已不存在」是确定性判定，不依赖时间、不依赖用户输入，
所以默认执行；需要先看再删时用 `session gc --dry-run`（只扫描、汇总，不改动）。
判定不出「谁是主人」时（库读不出、目录不存在）整条规则跳过，绝不按「读不到 =
没有主人」处理。

**B 档 · 时效**——按 mtime / 时间戳裁的缓存与日志，没有客观的「无主」判据，
只有「多旧算旧」的主观阈值，因此必须由 `--older-than Nd|Nh` 显式给出才启用。

**C 档 · 永不碰**——真相源与审计线索，任何情况下都不在候选集里：

- claude：`plugins/`、`statsig/`、`history.jsonl`、`audit/`、
  `projects/*/<sid>.jsonl` 转录本体、Desktop 的 `deleted_*` 墓碑
- codex：`memories/`、`history.jsonl`、`session_index.jsonl`、
  `state_5.sqlite` 的 `threads` 行、任何 rollout 文件
- antigravity：桌面版、CLI 和 IDE 的 `conversations/<cid>.db` 会话数据库

规则本身住在各 provider 模块的 `gc_candidates(older_than, note)` 里（与
`discover / owns_session / purge` 同一注册表接口，§7.3 规则 9），本模块只负责
汇总、门禁、执行与报告。

`--force`：只对会因 Desktop App 运行而跳过清理的 provider 生效（codex →
ChatGPT；antigravity → Antigravity / Antigravity IDE，与 `purge --force` 同范围）。
它们的 `gc_candidates` 额外接受 ``blocked`` 集合，把「本次确实因其运行而跳过」
的 App 名记进去；run 据此退出 App、重新扫描、执行，最后（含抛错）重新打开。
Claude Desktop 的跳过逻辑不纳入 `--force`。
"""
from __future__ import annotations

import io
import sqlite3
from contextlib import ExitStack, redirect_stderr
from dataclasses import replace
from typing import Iterable, List, Optional, Sequence

from . import antigravity as antigravity_provider
from . import claude as claude_provider
from . import codex as codex_provider
from . import safety
from .model import GcItem, inside, remove_tree
from .render import format_size
from .sqlite_util import apply_statements

PROVIDERS = {
    "codex": codex_provider,
    "claude": claude_provider,
    "antigravity": antigravity_provider,
}
AGENT_ORDER = ("codex", "claude", "antigravity")
# gc_candidates 接受 ``blocked``、可由 --force 退出并重开对应 App 的 provider
_RESTARTABLE = ("codex", "antigravity")


def _noop(*_args) -> None:
    pass


def scan(
    agents: Optional[Sequence[str]] = None,
    older_than: Optional[float] = None,
    note=None,
    blocked: Optional[set] = None,
) -> List[GcItem]:
    """只读地枚举回收候选。

    ``older_than`` 为 None 时只出 A 档；给了 cutoff（unix 秒，早于它即算过期）
    时 A + B 档一起出。``note`` 缺省静默——`session list` 的页脚也走这里，
    只读路径不该往 stdout 吐东西。给了 ``blocked`` 时，因 App 运行而跳过清理的
    App 名会被记进去（只有 ``_RESTARTABLE`` 里的 provider 会记）。
    """
    selected = list(agents) if agents else list(AGENT_ORDER)
    emit = note or _noop
    items: List[GcItem] = []
    for name in AGENT_ORDER:
        if name not in selected:
            continue
        extra = {"blocked": blocked} if blocked is not None and name in _RESTARTABLE else {}
        for item in PROVIDERS[name].gc_candidates(older_than=older_than, note=emit, **extra):
            if item.root is not None and not inside(item.path, item.root):
                emit(f"warning: skipped {item.path}: a symlink leads outside {item.root}")
                continue
            items.append(item)
    return items


def orphan_summary(agents: Optional[Sequence[str]] = None) -> tuple:
    """`session list` 页脚用：A 档无主的 (项数, 字节数)。异常一律当 0 处理。"""
    try:
        with redirect_stderr(io.StringIO()):  # 持有者探测的提醒留给真正清理的命令
            items = scan(agents)
    except Exception:  # noqa: BLE001 — 页脚是附赠信息，绝不能让它拖垮 list
        return 0, 0
    return sum(i.count for i in items), sum(i.size for i in items)


def orphan_summary_by_agent(agents: Optional[Sequence[str]] = None) -> dict:
    """按 Agent 聚合 A 档无主项数与字节数（供 `doctor` 细分展示），异常记为 0。"""
    selected = list(agents) if agents else list(AGENT_ORDER)
    summary = {name: {"count": 0, "size_bytes": 0} for name in AGENT_ORDER if name in selected}
    try:
        with redirect_stderr(io.StringIO()):
            items = scan(selected)
    except Exception:  # noqa: BLE001
        return summary
    for item in items:
        bucket = summary.setdefault(item.agent, {"count": 0, "size_bytes": 0})
        bucket["count"] += item.count
        bucket["size_bytes"] += item.size
    return summary


def _item_files(item: GcItem) -> List:
    """item 里需要做持有者探测的具体文件。目录全部摊开：漏查的文件可能正有人在写。"""
    if item.db is not None:
        return [item.db]
    if item.path is None:
        return []
    if item.path.is_dir():
        return [child for child in item.path.rglob("*") if child.is_file()]
    return [item.path]


def _held(items: Iterable[GcItem]) -> set:
    """返回被其它进程持有的 item 下标集合。

    先用一次 lsof 批量探测——绝大多数情况下没有任何持有者，到此为止；
    只有批量命中时才逐项复查，把「谁被持有」定位到具体条目。
    """
    items = list(items)
    everything = []
    for item in items:
        everything.extend(_item_files(item))
    if not everything or not safety.find_holders(everything):
        return set()
    return {
        index for index, item in enumerate(items)
        if safety.find_holders(_item_files(item))
    }


def _confirmed(item: GcItem, note) -> bool:
    """动手前最后核对一次归属；不再是无主的，或核对不出来，就跳过。"""
    if item.check is None:
        return True
    try:
        if item.check():
            return True
        reason = "it is in use again"
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        reason = str(exc)
    note(f"warning: skipped {item.agent} {item.category} {item.path or item.db}: {reason}")
    return False


def _remove_path(item: GcItem) -> None:
    """删除并执行收尾钩子；没删掉就抛 OSError，不执行收尾。"""
    path = item.path
    if path is None:
        return
    if path.is_dir() and not path.is_symlink():
        if item.root is None:
            raise OSError(f"cannot remove {path}: no storage root was given")
        remove_tree(path, item.root)
    elif item.root is not None and not inside(path, item.root):
        raise OSError(f"cannot remove {path}: a symlink leads outside {item.root}")
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    if item.after is not None:
        item.after(path)


def _totals(items: Iterable[GcItem]) -> dict:
    totals: dict = {}
    for item in items:
        bucket = totals.setdefault((item.agent, item.category), [0, 0])
        bucket[0] += item.count
        bucket[1] += item.size
    return totals


def preview_data(
    agents: Optional[Sequence[str]] = None,
    older_than: Optional[float] = None,
    force: bool = False,
) -> dict:
    """`session gc --dry-run --json`：返回结构化预览结果，不删除、不改写。"""
    blocked: set = set()
    warnings: List[str] = []
    items = scan(agents, older_than=older_than, note=warnings.append, blocked=blocked)
    totals = _totals(items)
    categories = []
    for agent in AGENT_ORDER:
        for (owner, category), (count, size) in totals.items():
            if owner == agent:
                categories.append({
                    "agent": agent,
                    "category": category,
                    "count": count,
                    "size_bytes": size,
                })
    return {
        "dry_run": True,
        "scope": "orphans" if older_than is None else "orphans+expired",
        "total_count": sum(c["count"] for c in categories),
        "total_size_bytes": sum(c["size_bytes"] for c in categories),
        "categories": categories,
        "blocked_apps": sorted(blocked),
        "would_restart_apps": sorted(blocked) if force else [],
        "warnings": warnings,
    }


def preview(
    agents: Optional[Sequence[str]] = None,
    older_than: Optional[float] = None,
    note=print,
    force: bool = False,
) -> int:
    """`session gc --dry-run`：只扫描并按类别汇总，不删除、不改写任何东西。

    ``force`` 时也不退出任何 App，只说明实际执行时会退出并重新打开哪些 App。
    """
    blocked: set = set()
    items = scan(agents, older_than=older_than, note=note, blocked=blocked)
    totals = _totals(items)
    for agent in AGENT_ORDER:
        for (owner, category), (count, size) in totals.items():
            if owner == agent:
                note(f"[dry-run] gc {agent}: {category} would remove={count} ({format_size(size)})")
    if force and blocked:
        apps = ", ".join(sorted(blocked))
        note(
            f"[dry-run] --force: would quit {apps} before cleanup and reopen afterwards; "
            "the cleanup skipped above would then run"
        )
    total_count = sum(bucket[0] for bucket in totals.values())
    total_size = sum(bucket[1] for bucket in totals.values())
    scope = "无主衍生物" if older_than is None else "无主衍生物 + 过期缓存"
    note(f"[dry-run] gc 合计: {scope} would remove={total_count} ({format_size(total_size)})；未做任何改动")
    return 0


def _scan_forced(agents, older_than, note, stack) -> List[GcItem]:
    """--force 的扫描：退出本次确实挡住清理的 App（reopen 登记在 ``stack``）后
    重新扫描——退出可能刷出新数据，候选必须以退出后的磁盘为准（同
    antigravity.purge）。被丢弃的那轮扫描的跳过警告不再输出。退出失败抛
    RuntimeError，绝不在 App 仍运行时继续。
    """
    stopped: set = set()
    while True:
        blocked: set = set()
        buffered: List[str] = []
        items = scan(agents, older_than=older_than, note=buffered.append, blocked=blocked)
        if not safety.quit_apps(blocked, True, "--force", stack, note, stopped):
            break
    for line in buffered:
        note(line)
    return items


def run(
    agents: Optional[Sequence[str]] = None,
    older_than: Optional[float] = None,
    note=print,
    force: bool = False,
) -> int:
    """执行回收；返回退出码（0 成功 / 1 业务错误）。

    报告是**事后**的：每类一行 ``gc <agent>: <类别> removed=<n> (<size>)``，
    末尾一行合计。被持有的条目跳过并打 ``warning:``，不阻断也不算失败。
    ``force`` 时先退出挡住清理的 App，结束后（含抛错）重新打开。
    """
    with ExitStack() as stack:
        if force:
            items = _scan_forced(agents, older_than, note, stack)
        else:
            items = scan(agents, older_than=older_than, note=note)
        return _execute(items, older_than, note)


def _execute(items: List[GcItem], older_than: Optional[float], note) -> int:
    held = _held(items)

    done: List[GcItem] = []
    by_db: dict = {}
    for index, item in enumerate(items):
        if index in held:
            target = item.db if item.db is not None else item.path
            note(f"warning: skipped (in use) {item.agent} {item.category}: {target}")
            continue
        if item.db is not None:
            by_db.setdefault(item.db, []).append(item)
        elif not _confirmed(item, note):
            continue
        elif item.apply is not None:
            # 内容改写候选：删的是文件内部的死引用，回调自己负责原子替换
            try:
                removed = item.apply()
            except (OSError, RuntimeError, ValueError) as exc:
                note(f"warning: skipped {item.agent} {item.category}: {exc}")
                continue
            if isinstance(removed, int):
                item = replace(item, count=removed)
            if item.count:
                done.append(item)
        else:
            try:
                _remove_path(item)
            except OSError as exc:
                note(f"warning: skipped {item.agent} {item.category}: {exc}")
                continue
            done.append(item)

    for db, group in by_db.items():
        group = [item for item in group if _confirmed(item, note)]
        if not group:
            continue
        statements = [stmt for item in group for stmt in item.statements]
        try:
            if group[0].agent == "codex":
                codex_provider._refuse_broken_stores([db])
            apply_statements(db, statements)
        except RuntimeError as exc:
            note(f"warning: skipped {db}: {exc}")
            continue
        done.extend(group)

    totals = _totals(done)

    for agent in AGENT_ORDER:
        for (owner, category), (count, size) in totals.items():
            if owner == agent:
                note(f"gc {agent}: {category} removed={count} ({format_size(size)})")
    total_count = sum(bucket[0] for bucket in totals.values())
    total_size = sum(bucket[1] for bucket in totals.values())
    scope = "无主衍生物" if older_than is None else "无主衍生物 + 过期缓存"
    note(f"gc 合计: {scope} removed={total_count} ({format_size(total_size)})")
    return 0
