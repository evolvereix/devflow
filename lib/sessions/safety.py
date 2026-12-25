"""purge 的安全模型：文件持有者探测、App 启停、残留扫描。

逐条继承自 codex-thread-purge（zsh 版）：
- 探测目标文件持有进程；无法核实时拒绝写入；
- 终止持有者前检查祖先 PID，拒绝自杀；
- Desktop App 运行中默认拒绝，purge --force / gc --force / refresh --restart-app
  才走 quit → 清理 → reopen；
- 清理后全量扫描残留字面量，有残留则以退出码 2 收场。
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from . import sqlite_util


def macos_path(env_name: str, relative_path: str) -> Optional[Path]:
    override = os.environ.get(env_name)
    if override:
        return Path(override)
    if sys.platform == "darwin":
        return Path.home() / relative_path
    return None


def _linux_fd_writable(proc_dir: Path, fd_name: str) -> bool:
    """/proc/<pid>/fdinfo/<fd> 的 flags 为只读（O_RDONLY）才判不可写；读不到则保守判可写。"""
    try:
        text = (proc_dir / "fdinfo" / fd_name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    for line in text.splitlines():
        if line.startswith("flags:"):
            raw = line.split(":", 1)[1].strip()
            try:
                return (int(raw, 8) & 3) != 0  # POSIX O_ACCMODE == 3, O_RDONLY == 0
            except ValueError:
                return True
    return True


# 可能持有会话文件的客户端进程名（/proc/<pid>/status 的 Name，最长 15 字符）
_CLIENT_PROCESS_RE = re.compile(
    r"codex|claude|chatgpt|agy|antigravity|language_server|node|electron", re.IGNORECASE
)


def _can_skip_process(proc_dir: Path) -> bool:
    """无权查看某进程的句柄时，能否当它与会话文件无关。

    普通用户看不到其他用户（含 root）进程的句柄，也看不到自己名下受保护的进程
    （ssh-agent、systemd 的 sd-pam 等）；一律拒绝会让清理命令在 Linux 上完全不可用。
    只有自己名下、名字像 Agent 客户端的进程才可能正在写会话，这时仍要拒绝。
    """
    try:
        text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return True  # 进程已退出，或 hidepid 隐藏了其他用户的进程
    fields = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    uid = fields.get("Uid", "").split()
    if not uid:
        return False
    return uid[0] != str(os.getuid()) or not _CLIENT_PROCESS_RE.match(fields.get("Name", "").strip())


def linux_file_holders(
    files: Iterable[Path], proc_root: Path = Path("/proc"), *, writable_only: bool = False,
    skipped: Optional[set] = None,
) -> dict[Path, set[int]]:
    """按设备号和 inode 对照打开的文件，覆盖通过硬链接打开同一文件的情况。

    ``skipped`` 收集无权查看而跳过的 PID（见 ``_can_skip_process``）。
    """
    targets = {}
    for path in files:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        targets.setdefault((stat.st_dev, stat.st_ino), []).append(path)
    holders = {}
    if not targets:
        return holders
    for process in proc_root.iterdir():
        if not process.name.isdigit():
            continue
        try:
            for fd in (process / "fd").iterdir():
                try:
                    stat = fd.stat()
                except FileNotFoundError:  # 枚举之后句柄已经关闭
                    continue
                matched = targets.get((stat.st_dev, stat.st_ino), ())
                if not matched:
                    continue
                if writable_only and not _linux_fd_writable(process, fd.name):
                    continue
                for path in matched:
                    holders.setdefault(path, set()).add(int(process.name))
        except (FileNotFoundError, ProcessLookupError):  # 枚举之后进程已经退出
            continue
        except PermissionError:
            if not _can_skip_process(process):
                raise
            if skipped is not None:
                skipped.add(int(process.name))
    return holders


_skip_warned = False


def _warn_skipped(skipped: set) -> None:
    """一次命令会探测多轮，同一提醒只打一次。"""
    global _skip_warned
    if not skipped or _skip_warned:
        return
    _skip_warned = True
    print(
        f"warning: no permission to inspect open files of {len(skipped)} process(es)"
        " (other users' or protected); assuming they do not use the target files",
        file=sys.stderr,
    )


def _parse_lsof_writers(output: str) -> List[int]:
    """解析 ``lsof -F pfa``：仅忽略明确标注 ``ar`` 的只读句柄，其余保守按可写计入。"""
    writers = set()
    pid = None
    fd_open = False
    fd_access = None

    def flush_fd():
        if pid is not None and fd_open and fd_access != "r":
            writers.add(pid)

    for line in output.splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag == "p":
            flush_fd()
            fd_open = False
            fd_access = None
            try:
                pid = int(value)
            except ValueError:
                pid = None
        elif tag == "f":
            flush_fd()
            fd_open = True
            fd_access = None
        elif tag == "a":
            fd_access = value
    flush_fd()
    return sorted(writers)


def _find_holders(paths: Iterable[Path], *, writable_only: bool) -> List[int]:
    """返回持有目标文件的 PID；访问失败不得解释为无人持有（Linux 的例外见 ``_can_skip_process``）。"""
    try:
        if sys.platform == "linux":
            skipped: set = set()
            holders = linux_file_holders(paths, writable_only=writable_only, skipped=skipped)
            if not writable_only:  # find_writers 只服务于只读快照的判断，不提醒
                _warn_skipped(skipped)
            return sorted({pid for pids in holders.values() for pid in pids})
        files = []
        for path in paths:
            try:
                path.stat()
            except FileNotFoundError:
                continue
            files.append(path)
        if not files:
            return []
        if not shutil.which("lsof"):
            raise RuntimeError("lsof is required to verify open files")
        base = ["lsof", "-F", "pfa", "--"] if writable_only else ["lsof", "-t", "--"]
        outputs = []
        # 一次传入的路径过多会超出 ARG_MAX（E2BIG），按参数字节数分批探测。
        for batch in _arg_batches(files, LSOF_ARG_BYTES):
            proc = subprocess.run([*base, *batch], capture_output=True, text=True)
            # lsof 以 1 表示没有匹配，或多个路径中仅部分匹配；实际错误会附诊断。
            if proc.returncode not in (0, 1) or proc.stderr.strip():
                raise RuntimeError("lsof could not verify open files")
            outputs.append(proc.stdout)
    except OSError as exc:
        raise RuntimeError(f"could not verify open files: {exc}") from exc
    pids = set()
    for output in outputs:
        if writable_only:
            pids.update(_parse_lsof_writers(output))
            continue
        for line in output.split():
            try:
                pids.add(int(line))
            except ValueError:
                continue
    return sorted(pids)


# 单次 lsof 调用的路径参数字节上限；低于 macOS 的 ARG_MAX（1 MiB，环境变量也占用其中）。
LSOF_ARG_BYTES = 512 * 1024


def _arg_batches(paths: List[Path], limit: int) -> Iterable[List[Path]]:
    """按参数字节数（含结尾 NUL 和 argv 指针）切分路径，单个超长路径独占一批。"""
    batch: List[Path] = []
    size = 0
    for path in paths:
        cost = len(os.fsencode(path)) + 9
        if batch and size + cost > limit:
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += cost
    if batch:
        yield batch


def find_holders(paths: Iterable[Path]) -> List[int]:
    """返回持有目标文件的 PID；访问失败不得解释为无人持有。"""
    return _find_holders(paths, writable_only=False)


def find_writers(paths: Iterable[Path]) -> List[int]:
    """返回以可写方式持有目标文件的 PID（忽略只读监听如 kqueue/O_RDONLY）。"""
    return _find_holders(paths, writable_only=True)


def refuse_other_writers(path: Path) -> None:
    """共用文件正被别的进程以可写方式打开时拒绝改写：替换后它会继续写进旧文件。"""
    writers = [pid for pid in find_writers([path]) if pid != os.getpid()]
    if writers:
        raise RuntimeError(
            f"{path} is open for writing by pid(s)={','.join(map(str, writers))}; close them first"
        )


def _pid_label(pid: int, field: str) -> str:
    """补充占用者提示；无法读取进程描述时仍可按已知 PID 报告。"""
    try:
        proc = subprocess.run(["ps", "-p", str(pid), "-o", field], capture_output=True, text=True)
    except OSError:
        return ""
    return proc.stdout.strip()


def describe_pid(pid: int) -> str:
    # 完整 command= 可能包含 API key、代理密码、提示词和私有路径。
    # 诊断只需要知道哪个可执行文件持有文件，不要把参数写入日志。
    return _pid_label(pid, "comm=").rsplit("/", 1)[-1] or "unknown"


def command_line(pid: int) -> str:
    """完整命令行，只用来解析启动参数；里面可能有凭据和提示词，不能打印。"""
    return _pid_label(pid, "command=")


def parent_app(pid: int) -> str:
    """pid 的父进程名（用于说明「谁起的这个 app-server」）。"""
    ppid = _pid_label(pid, "ppid=")
    if not ppid.isdigit() or int(ppid) <= 1:
        return ""
    return _pid_label(int(ppid), "comm=").rsplit("/", 1)[-1]


def is_ancestor_pid(candidate: int) -> bool:
    """candidate 是否是当前进程的祖先（终止它等于自杀）。"""
    current = os.getpid()
    while current > 1:
        if current == candidate:
            return True
        proc = subprocess.run(
            ["ps", "-p", str(current), "-o", "ppid="], capture_output=True, text=True
        )
        raw = proc.stdout.strip()
        if not raw.isdigit():
            break
        current = int(raw)
    return False


def terminate_pids(pids: Iterable[int], note) -> None:
    pids = list(pids)
    for pid in pids:
        note(f"terminating holder pid={pid}")
        try:
            os.kill(pid, 15)
        except (ProcessLookupError, PermissionError):
            pass
    for _ in range(10):
        if not any(_alive(pid) for pid in pids):
            break
        time.sleep(1)
    for pid in pids:
        if _alive(pid):
            try:
                os.kill(pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
    time.sleep(1)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def app_running(app_name: str) -> bool:
    if sys.platform != "darwin":
        return False
    exact = subprocess.run(["pgrep", "-x", app_name], capture_output=True)
    if exact.returncode == 0:
        return True
    # macOS may expose the bundle executable as its absolute path in `comm`.
    bundle_executable = {
        "ChatGPT": "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT",
        "Antigravity": "/Applications/Antigravity.app/Contents/MacOS/",
        "Antigravity IDE": "/Applications/Antigravity IDE.app/Contents/MacOS/",
    }.get(app_name)
    if bundle_executable:
        proc = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True)
        return any(line.strip().startswith(bundle_executable) for line in proc.stdout.splitlines())
    return False


def quit_app(app_name: str) -> bool:
    if sys.platform != "darwin":
        raise RuntimeError(f"desktop control for {app_name} is supported only on macOS")
    subprocess.run(
        ["osascript", "-e", f'tell application "{app_name}" to quit'],
        capture_output=True,
    )
    for _ in range(20):
        if not app_running(app_name):
            return True
        time.sleep(1)
    return not app_running(app_name)


def open_app(app_name: str) -> bool:
    if sys.platform != "darwin":
        raise RuntimeError(f"desktop control for {app_name} is supported only on macOS")
    return subprocess.run(["open", "-a", app_name], capture_output=True).returncode == 0


def reopen_app(app_name: str, note, failed: Optional[set] = None) -> bool:
    """重新打开 App；失败只打 ``warning:``、记进 ``failed``，绝不抛异常。

    它总在清理之后（多半在 ExitStack 回调里）执行：清理成功时不能因为它把
    退出码改成 1，清理抛错时也不能让它盖掉原始错误。
    """
    note(f"opening {app_name}")
    try:
        opened = open_app(app_name)
    except (OSError, RuntimeError):
        opened = False
    if not opened:
        note(f"warning: cannot open {app_name}; open it manually")
        if failed is not None:
            failed.add(app_name)
    return opened


def quit_apps(apps, restart, flag, stack, note, stopped, reopen_failed: Optional[set] = None) -> bool:
    """退出 ``apps`` 里仍在运行、且不在 ``stopped`` 里的 App，并在 ``stack``
    （ExitStack）上登记 reopen——无论后续成功还是抛错，退出栈时都会重新打开；
    重新打开失败只告警（见 ``reopen_app``），失败的 App 记进 ``reopen_failed``。

    ``restart`` 为假时遇到运行中的 App 直接拒绝（提示加 ``flag``）。返回本轮
    是否退出了新的 App：退出可能刷出新数据，调用方据此重新规划。
    """
    changed = False
    for app in sorted(set(apps) - stopped):
        if not app_running(app):
            continue
        if not restart:
            raise RuntimeError(f"{app} is running; quit {app} first or pass {flag}")
        note(f"quitting {app}")
        if not quit_app(app):
            raise RuntimeError(f"{app} did not quit")
        stopped.add(app)
        stack.callback(reopen_app, app, note, reopen_failed)
        changed = True
    return changed


def residual_scan(
    ids: Iterable[str], roots: Iterable[Path], unreadable: Optional[set] = None,
) -> List[str]:
    """扫描 roots 下仍提到任一 session id 的路径：内容含字面量的文件，加上名字
    含 id 的文件 / 目录（以 sid 命名的衍生物内容里未必有 id，只查内容会漏）。

    内容扫描优先 rg（快、二进制友好）；缺席时退化为 Python 逐文件扫描。
    ``unreadable`` 收集读不了的文件和目录：里面有没有残留无从得知，调用方不能据此报告干净。
    """
    ids = [i for i in ids if i]
    targets = [p for p in (Path(r) for r in roots) if p.exists()]
    if not ids or not targets:
        return []
    named = _name_hits(ids, targets)
    inside = tuple(h + os.sep for h in named)
    return named + [
        h for h in _content_hits(ids, targets, unreadable)
        if h not in named and not h.startswith(inside)
    ]


def _name_hits(ids: List[str], targets: List[Path]) -> List[str]:
    """名字含 id 的路径；命中的目录不再往下走（整目录算一条）。"""
    hits = []
    for root in targets:
        if not root.is_dir():
            if any(i in root.name for i in ids):
                hits.append(str(root))
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            for name in list(dirnames):
                if any(i in name for i in ids):
                    hits.append(os.path.join(dirpath, name))
                    dirnames.remove(name)
            hits.extend(
                os.path.join(dirpath, name) for name in filenames if any(i in name for i in ids)
            )
    return hits


_RG_ERROR_RE = re.compile(r"rg: (.+?): .*\(os error (\d+)\)$")


def _rg_unreadable(stderr: str) -> Optional[set]:
    """rg 报错里读不了的路径（扫描途中消失的不算）；有认不出的报错时返回 None。"""
    paths = set()
    for line in stderr.splitlines():
        match = _RG_ERROR_RE.match(line)
        if match is None:
            return None
        if int(match[2]) != errno.ENOENT:
            paths.add(Path(match[1]))
    return paths


def _content_hits(ids: List[str], targets: List[Path], unreadable: Optional[set] = None) -> List[str]:
    if unreadable is None:
        unreadable = set()
    if shutil.which("rg"):
        pattern = "|".join(re.escape(i) for i in ids)
        # 客户端目录可能本身是 Git 仓库：不能让 .gitignore / .ignore 或用户的 rg 配置漏掉文件
        proc = subprocess.run(
            ["rg", "--no-config", "--no-ignore", "--hidden", "-a", "-l", pattern]
            + [str(t) for t in targets],
            capture_output=True, text=True,
        )
        failed = _rg_unreadable(proc.stderr) if proc.returncode not in (0, 1) else set()
        if failed is not None:
            unreadable.update(failed)
            return [line for line in proc.stdout.split("\n") if line]
        # rg 自身出错（不是个别文件读不了）：结果不可信，改用 Python 扫描
    needles = [i.encode() for i in ids]
    hits = []

    def failed_path(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError) and exc.filename:
            unreadable.add(Path(exc.filename))

    def files_in(root: Path) -> Iterable[Path]:
        if not root.is_dir():
            yield root
            return
        for dirpath, _dirs, names in os.walk(root, onerror=failed_path):
            for name in names:
                yield Path(dirpath, name)

    for root in targets:
        for path in files_in(root):
            try:
                if not path.is_file():
                    continue
                data = path.read_bytes()
            except OSError as exc:
                failed_path(exc)
                continue
            if any(needle in data for needle in needles):
                hits.append(str(path))
    return hits


def report_unreadable(note, unreadable: Iterable[Path], shown: int = 10) -> None:
    paths = sorted(str(path) for path in unreadable)
    for path in paths[:shown]:
        note(f"verification unreadable: {path}")
    if len(paths) > shown:
        note(f"verification unreadable: … and {len(paths) - shown} more")


# --------------------------------------------------------------------------
# 残留清单：把「路径列表」翻译成人能读的判断
# --------------------------------------------------------------------------

_DB_MARKERS = (".sqlite", ".db")

Classifier = Callable[[Path], Optional[Tuple[bool, str]]]


def _is_db_file(path: Path) -> bool:
    name = path.name
    return any(marker in name for marker in _DB_MARKERS) and not name.endswith(("-wal", "-shm"))


def describe_residual(
    path: Path, ids: List[str], own_files: Iterable[Path] = (), classify: Optional[Classifier] = None,
    own_ids: Optional[set] = None, unreadable: Optional[set] = None,
) -> Tuple[bool, str]:
    """一条残留路径 → (是否目标 session 本体, 说明)。

    本体 = 目标自己的文件还在 / 库里自己的行还在，那才是清理没做完；
    其余都是别的记录提到了这个 id。``classify`` 让 provider 先按自己的
    文件形状判（codex 的子线程 rollout 等），返回 None 时落到通用规则。
    ``own_ids`` 收集确切本体 id；classifier 按文件内容识别的 id 由其自行填入。
    ``unreadable`` 收集无法读取的数据库路径。"""
    named_ids = {sid for sid in ids if sid in path.name}
    if classify is not None:
        verdict = classify(path)
        if verdict is not None:
            if verdict[0] and own_ids is not None:
                own_ids.update(named_ids)
            return verdict
    own_set = {str(p) for p in own_files}
    if str(path) in own_set or named_ids:
        if own_ids is not None:
            own_ids.update(named_ids)
        return True, "the session's own file still exists — cleanup incomplete"
    if _is_db_file(path):
        found = sqlite_util.mentions(path, ids, own_ids=own_ids)
        if found is None:
            if unreadable is not None:
                unreadable.add(path)
            return False, "could not be read right now; inspect the store and rerun purge to re-check"
        if not found:
            return False, "matched only free/WAL pages, no live row mentions it; rerun purge to re-check"
        own_hits = [f for f in found if f[3]]
        cells = ", ".join(f"{t}.{c}×{n}" for t, c, n, _ in (own_hits or found)[:6])
        if len(found) > 6:
            cells += ", …"
        if own_hits:
            return True, f"the session's own rows still exist — cleanup incomplete: {cells}"
        return False, f"other rows merely mention the id: {cells}"
    if path.suffix == ".jsonl":
        lines = _matching_lines(path, ids)
        return False, f"another session's log mentions the id in {lines} line(s)"
    return False, "mentions the id (not a store of the purged session)"


def _matching_lines(path: Path, ids: List[str]) -> int:
    needles = [i.encode() for i in ids]
    total = 0
    try:
        with open(path, "rb") as fh:
            for line in fh:
                if any(n in line for n in needles):
                    total += 1
    except OSError:
        return 0
    return total


def report_residual(
    note, residual: List[str], ids: List[str], own_files: Iterable[Path] = (),
    classify: Optional[Classifier] = None,
    own_ids: Optional[set] = None, unreadable: Optional[set] = None,
) -> bool:
    """打印残留清单（每行：路径 — 判断），返回是否有本体残留。"""
    entries = [
        (path, *describe_residual(Path(path), ids, own_files, classify, own_ids, unreadable))
        for path in residual
    ]
    own_left = any(own for _, own, _ in entries)
    note(f"remaining mentions of the purged id(s) — {len(entries)} file(s):")
    for path, own, text in entries:
        note(f"  {'!! ' if own else ''}{path} — {text}")
    return own_left
