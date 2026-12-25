"""Codex provider：discover / purge / refresh / gc_candidates。

移植后由残留扫描抓出的增量清理面（2026-09-04）：
- ``.codex-global-state.json``（及 ``.bak``）——新版 Desktop 文件名带前导点，
  且 id 会出现在 ``unread-thread-ids-by-host-v1`` 等新键；见 _scrub_global_state；
- ``memories_1.sqlite`` 的 ``jobs.worker_id``——记忆整理任务记录执行线程 id。

「无项目对话」的清理面（2026-09-05）：Desktop 在 ``~/Documents/Codex`` 下给对话
建的工作目录，以及它在 ``.codex-global-state.json`` / ``config.toml`` 里留下的
引用。目录归属那个对话，对话没了就连同产出一起删——``purge`` 顺着目标 thread 的
cwd 删（形状匹配才动），``gc`` 靠「主人还在不在」补删 purge 够不着的（那些残留
不含 session id，字面量清理抓不到）。

``visualizations/YYYY/MM/DD/<thread id>/``（2026-09-24）：Desktop 给 thread 建的
图表产出目录。purge 按名删掉 ``<id>/`` 后顺带收走空掉的日期骨架；不经 purge
删掉的对话留下的孤儿目录与空日期目录归 gc（实测真实 home 里已积了几个）。

内部按职责拆分为 ``_common`` / ``_discover`` / ``_provider`` / ``_workdirs`` /
``_purge`` / ``_gc`` 六个无环子模块（下划线前缀避免与 ``discover``、``purge`` 等
公开函数名冲突）。对包对象的 ``setattr`` / ``delattr``（例如测试里的
``mock.patch.object(codex, "_official_delete")``）会自动同步到引用该符号的子模块，
与原单文件保持 100% 兼容。
"""
from __future__ import annotations

import sys
import types

from _vendor import tomli  # noqa: F401

from .. import safety  # noqa: F401
from . import (
    _common,
    _discover,
    _gc,
    _provider,
    _purge,
    _workdirs,
)

_SUBMODULES = (
    _common,
    _discover,
    _provider,
    _workdirs,
    _purge,
    _gc,
)
_SKIP = frozenset({
    "annotations", "io", "json", "os", "re", "shutil", "sqlite3", "subprocess", "sys", "time",
    "ExitStack", "partial", "Path", "Dict", "Iterable", "List", "Optional",
    "tomli", "safety", "GcItem", "SessionInfo",
})

for _mod in _SUBMODULES:
    for _name, _val in _mod.__dict__.items():
        if _name.startswith("__") or _name in _SKIP:
            continue
        globals()[_name] = _val


class _CodexPackage(types.ModuleType):
    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if name.startswith("__") and name.endswith("__"):
            return
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                delattr(mod, name)


_module = sys.modules[__name__]
_module.__class__ = _CodexPackage
