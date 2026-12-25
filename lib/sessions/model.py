"""Session 数据模型与两个 provider 共用的小工具。"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Optional

# 会话没有可确定的 profile 时显示的值；--profile 也用它选出这类会话。
NO_PROFILE = "-"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass
class SessionInfo:
    agent: str                       # "codex" | "claude" | "antigravity"
    session_id: str
    updated_at: Optional[float]      # unix 秒
    title: str = ""
    cwd: str = ""
    # "cloud+local" | "desktop+local" | "desktop-deleted" | "local-only"
    visibility: str = "local-only"
    path: Optional[Path] = None      # transcript 文件
    head: str = ""                   # 首个 user 消息预览
    tail: str = ""                   # 最后一条消息预览
    archived: bool = False
    size_bytes: Optional[int] = None  # 会话体量（transcript 文件大小或库内内容字节数）
    desktop_title: str = ""           # Desktop 侧栏显示的名字（claude：面板条目 title；codex：目录缓存 display_title）；有值时 title 取它，真相源的名字只作回退（不做同步）
    model_provider: str = ""          # Codex thread 持久化的 provider；其它 Agent 为空串
    surface: str = ""                 # 客户端来源端（例如 antigravity: app / ide / cli）
    profile: Optional[str] = None
    inferred_profile: Optional[str] = None
    running_profile: Optional[str] = None
    is_subagent: bool = False         # 是否为 subagent（孤儿 subagent 或 --include-subagents 展开项）
    parent_id: Optional[str] = None   # subagent 的直接父会话 ID（未知时为 None）
    subagent_count: int = 0           # 该会话名下存活的 subagent 总数（含多级子孙）
    subagent_ids: List[str] = field(default_factory=list)
    prior_session_ids: List[str] = field(default_factory=list)  # 同对话 rewind / 切换留下的历史快照 ID

    def display_profile(self) -> tuple[str, str]:
        if self.profile:
            return self.profile, "会话记录"
        if self.running_profile:
            return self.running_profile, "运行中进程的启动参数"
        if self.inferred_profile:
            return self.inferred_profile, "按会话的模型服务商与当前配置唯一匹配（推断）"
        # 没有 profile 就是没有：不拿 provider 名（如 openai）顶替，provider 单独显示。
        return NO_PROFILE, ""


def clip(text: str, limit: int) -> str:
    """预览用：压平空白，超长截断；limit 不为正时返回空串。"""
    if limit <= 0:
        return ""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def is_uuid(value: str) -> bool:
    return bool(UUID_RE.match(value))


def children_map(parents: dict) -> dict:
    """将 child -> {parent_ids} 转为 parent -> {child_ids}（只保留合法 UUID 子项）。"""
    children: dict = {}
    for child, parent_ids in parents.items():
        if is_uuid(child):
            for parent in parent_ids:
                children.setdefault(parent, set()).add(child)
    return children


def expand_descendants(children: dict, requested: Iterable[str]) -> set:
    """从 requested 出发沿 children 展开全部子孙（含自身，防环）。"""
    targets = set(requested)
    pending = list(targets)
    while pending:
        descendants = children.get(pending.pop(), set()) - targets
        targets.update(descendants)
        pending.extend(descendants)
    return targets


def root_ancestor(sid: str, parents: dict, universe: set) -> str:
    """沿 universe 内现存父节点上溯最顶层祖先（防环，多父时按字典序稳定选择）。"""
    root = sid
    seen = {sid}
    while True:
        live_parents = sorted((parents.get(root, set()) & universe) - seen)
        if not live_parents:
            break
        root = live_parents[0]
        seen.add(root)
    return root


def project_root(cwd: str) -> Optional[Path]:
    if not cwd:
        return None
    path = Path(cwd)
    if path.is_absolute():
        for directory in (path, *path.parents):
            if (directory / ".git").exists():
                return directory
    return path


def read_tail_lines(path: Path, max_bytes: int = 65536) -> list:
    """读文件末尾 max_bytes 内的完整行（首行可能被截断，调用方自行容错）。"""
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            fh.readline()  # 丢弃被截断的半行
        data = fh.read()
    # 同 _jsonl_stripped：不能用 splitlines()，它会在 U+2028 等字符处切断记录
    return data.decode("utf-8", errors="replace").split("\n")


def _jsonl_stripped(raw: bytes, path: Path, id_field: str, ids: list) -> Optional[bytes]:
    """剔除 ``id_field`` 命中 ids 的行，其余行的字节原样保留；没有命中返回 None。

    只按 ``\n`` 分行：JSON 字符串里可以有未转义的 U+2028 / U+2029 / U+0085，
    ``str.splitlines()`` 会在那里把一条记录切成两半。
    """
    kept = []
    dropped = False
    for line in io.BytesIO(raw):
        if line.strip():
            try:
                record = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError as exc:
                raise RuntimeError(f"invalid JSONL: {path}") from exc
            if not isinstance(record, dict):
                raise RuntimeError(f"invalid JSONL: {path}")
            if record.get(id_field) in ids:
                dropped = True
                continue
        kept.append(line)
    return b"".join(kept) if dropped else None


def jsonl_mentions(path: Path, id_field: str, ids: list) -> bool:
    """共用的 JSONL 里有没有 ids 的行；坏行抛 RuntimeError，文件不存在算没有。"""
    return path.is_file() and _jsonl_stripped(path.read_bytes(), path, id_field, ids) is not None


def _stamp(path: Path) -> tuple:
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns


def rewrite_file(path: Path, transform: Callable, attempts: int = 5) -> bool:
    """就地改写一个别人也会写的文件，所有内容改写都走这里；返回有没有改。

    ``transform`` 拿到全部字节，返回新内容，或返回 None 表示不用改。写完临时文件再原子
    替换；读完到替换之间文件变过就重读重算，不能用旧内容盖掉别人刚写的。连续几次都在
    变就报错。``path`` 是符号链接时改它指向的文件，链接本身保留。
    """
    path = Path(os.path.realpath(path))
    for _ in range(attempts):
        try:
            stamp = _stamp(path)
            raw = path.read_bytes()
        except FileNotFoundError:
            return False
        content = transform(raw)
        if content is None or content == raw:
            return False
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            os.chmod(tmp, path.stat().st_mode & 0o7777)
            if _stamp(path) == stamp:
                os.replace(tmp, path)
                return True
        except FileNotFoundError:  # 目标在此期间被删掉或搬走了，不能再写回来
            return False
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    raise RuntimeError(f"{path} keeps changing while being rewritten; rerun the command to finish the cleanup")


def rewrite_jsonl(path: Path, id_field: str, ids: list) -> None:
    """从多个会话共用的 JSONL 里剔除 ids 的行。"""
    rewrite_file(path, lambda raw: _jsonl_stripped(raw, path, id_field, ids))


def older(path: Path, cutoff: float) -> bool:
    """``path`` 现在的修改时间是否仍早于 ``cutoff``；已经不在了算否。"""
    try:
        return path.stat().st_mtime < cutoff
    except FileNotFoundError:
        return False


def whole_sessions(found: List["SessionInfo"], selected: List["SessionInfo"]) -> tuple:
    """按 id 删除前的筛选：返回 (每个 id 一条的会话, 只有一部分被选中的 id)。

    同一个 id 可以有几份记录（如几个项目目录里各有一份转录），删除按 id 会全部删掉：
    只有它的每一份都被选中，这个 id 才算选中。
    """
    chosen = {id(info) for info in selected}
    partly = {info.session_id for info in found if id(info) not in chosen}
    whole = {}
    for info in selected:
        newest = whole.get(info.session_id, info)
        if info.session_id not in partly and (info.updated_at or 0) >= (newest.updated_at or 0):
            whole[info.session_id] = info
    return list(whole.values()), sorted(partly & {info.session_id for info in selected})


def extract_text(content) -> str:
    """从 message content（字符串或 [{type, text}, ...]）里抠纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def looks_like_prose(text: str) -> bool:
    """过滤 <environment_context> / <user_instructions> 这类包装块。"""
    stripped = text.lstrip()
    return bool(stripped) and not stripped.startswith("<")


@dataclass
class GcItem:
    """`session gc` 的一个回收候选：文件系统路径，或某个库里的一批行。

    ``path`` / ``db`` / ``apply`` 三选一：
    - 文件/目录候选：``path`` 指向要删的对象，``count`` 恒为 1，``size`` 是占用字节；
    - SQL 候选：``db`` 是目标库，``statements`` 是 ``(sql, params)`` 列表，
      ``count`` 是命中的行数，``size`` 记 0（行占的字节由 VACUUM 决定，不预估）。
    - 内容改写候选：要删的东西住在文件**内部**（JSON 里的死引用、TOML 里的失效
      条目），删路径就把活数据一起删了。``apply`` 是无参回调，run 时调用一次
      就地改写，``count`` 是剔掉的条目数、``size`` 记 0；scan 只算 count，不落笔。
      回调返回整数时，报告以它为准（执行时重新核对，可能比 scan 时少）。
      空目录候选同时带 ``path`` 和 ``apply``：``path`` 供报告，删除走 ``apply``。
    ``check`` 在动手前最后问一次「现在还是没有主人吗」：返回 False 或抛错就跳过这一条。
    扫描和删除之间可能有新会话接手，scan 时的结论不能直接拿来删。
    ``root`` 是这条候选所属的存储目录；``path`` 实际不在它里面时不删（见 ``inside``）。
    ``after`` 是删除成功后的收尾钩子（落墓碑、删同 pid 兄弟文件、剪空父目录等），
    由各 provider 就近定义，gc.py 不认识具体语义。
    """

    agent: str                       # "codex" | "claude"
    category: str                    # 报告里的类别名（同类合并计数）
    tier: str = "A"                  # "A" 无主（默认执行）| "B" 时效（--older-than 才启用）
    path: Optional[Path] = None
    db: Optional[Path] = None
    statements: tuple = ()
    count: int = 1
    size: int = 0
    after: Optional[Callable] = field(default=None, repr=False)
    apply: Optional[Callable] = field(default=None, repr=False)
    check: Optional[Callable] = field(default=None, repr=False)
    root: Optional[Path] = None


def inside(path: Path, root: Path) -> bool:
    """``path`` 实际位置是否在 ``root`` 里：中间某层是指向外面的符号链接就不算。

    ``root`` 自己可以是链接（用户把整个存储目录搬走了）；``path`` 自己是链接时看链接
    所在的位置，因为删的是链接本身。
    """
    try:
        parent, base = path.parent.resolve(), root.resolve()
    except (OSError, RuntimeError):
        return False
    return path.name not in ("", "..") and (parent == base or base in parent.parents)


def remove_file(path: Path, root: Path) -> None:
    """删除 ``root`` 里的单个文件；经过符号链接到了外面就抛 OSError，已经不在不算错。"""
    if not inside(path, root):
        raise OSError(f"cannot remove {path}: a symlink leads outside {root}")
    path.unlink(missing_ok=True)


def remove_tree(path: Path, root: Path) -> None:
    """整目录删除，所有递归删除都走这里：``path`` 必须真的在 ``root`` 里面。

    删完目录还在就抛 OSError（带首个失败原因），不当作已删除。
    """
    if path.is_symlink() or not inside(path, root):
        raise OSError(f"cannot remove {path}: a symlink leads outside {root}")
    errors = []
    shutil.rmtree(path, onerror=lambda _func, _path, info: errors.append(info[1]))
    if os.path.lexists(path):
        raise OSError(f"cannot remove {path}: {errors[0] if errors else 'it still exists'}")


def dir_size(path: Path) -> int:
    """目录占用字节（尽力而为：读不到的条目跳过）。"""
    if path.is_file() or path.is_symlink():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_file() and not child.is_symlink():
                total += child.stat().st_size
        except OSError:
            continue
    return total
