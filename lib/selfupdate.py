"""`devflow-cli update` —— CLI 自身的自更新，默认顺带更新已装的 skill 插件。

`update` 是设计语言里刻意的例外：它作用于 CLI 自己，没有名词对象可以挂，
所以是根级动词而不是某个名词域下的动词。

更新方式是「就地 fetch + 快进」：
运行中的这份 clone 就是更新对象，git 自己保证可回滚（`git reset --hard`），
不需要备份目录与恢复逻辑。

CLI 更新成功（或已是最新）后，默认接着执行 `devflow-cli plugin update` 的同一套逻辑
（lib/plugin.py），只处理已装插件的客户端；`--cli-only` 跳过这一步。这份 clone 里没有
.claude-plugin/marketplace.json（单测 fixture、单文件版）时自动跳过，不触碰任何客户端。

argparse 注册（register）与核心逻辑（perform_update）分开：核心逻辑只依赖传入的
root: Path，因此单测可以在临时目录里造一个 bare origin + clone 直接驱动它；
插件那一步的外部命令走可注入的 plugin_runner / plugin_which。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import plugin as plugins_mod

# 宿主（bin/devflow-cli）注入的错误类型，保证 `error: ...` 出错口径一致。
_CLI_ERROR = RuntimeError

# CLI 版本读取自 lib/_version.py；发版时与三份 plugin.json 保持统一版本。
VERSION_FILE_PARTS = ("lib", "_version.py")
_VERSION_RE = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
# 各客户端具体跑哪些命令见 lib/plugin.py（Codex 没有 `plugin update`，由那里处理差异）。
SKILL_CHANNEL_HINT = (
    "devflow-cli update 默认一并更新 skill（已装插件的 Claude Code / Codex / Antigravity）；"
    "也可以单独运行 devflow-cli plugin update"
)


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def _git(root: Path, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    """在 root 里跑一条 git；check=True 时失败抛宿主错误并带上 git 的原文。"""
    completed = subprocess.run(
        ["git", *args], cwd=str(root), text=True, capture_output=True, env=plugins_mod.child_env()
    )
    if check and completed.returncode != 0:
        detail = plugins_mod.redact((completed.stderr or completed.stdout).strip())
        raise _CLI_ERROR(f"git {' '.join(args)} 失败：{detail}")
    return completed


def _git_out(root: Path, args: List[str]) -> str:
    return _git(root, args).stdout.strip()


def is_git_checkout(root: Path) -> bool:
    # .git 可能是目录（普通 clone）或文件（worktree / submodule），两种都算。
    return (root / ".git").exists()


def read_version(root: Path) -> str:
    """读这份 clone 的版本号；读不到时给 0.0.0，不因此中断更新。"""
    try:
        match = _VERSION_RE.search(root.joinpath(*VERSION_FILE_PARTS).read_text(encoding="utf-8"))
    except OSError:
        return "0.0.0"
    return match.group(1) if match else "0.0.0"


def default_ref(root: Path) -> str:
    """优先使用当前上游分支，其次使用 origin 的默认分支。"""
    upstream = _git(
        root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], check=False
    )
    if upstream.returncode == 0:
        return upstream.stdout.strip().split("/", 1)[-1]
    origin_head = _git(root, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], check=False)
    if origin_head.returncode == 0:
        return origin_head.stdout.strip().removeprefix("origin/")
    branch = _git(root, ["symbolic-ref", "--short", "HEAD"], check=False)
    if branch.returncode == 0:
        return branch.stdout.strip()
    raise _CLI_ERROR("无法确定要更新的分支，请用 --ref 指定分支或 tag")


def current_branch(root: Path) -> str:
    """当前分支名；detached HEAD 时返回字面量 HEAD。"""
    return _git(root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip() or "HEAD"


def is_dirty(root: Path) -> bool:
    """跟踪文件有改动才算脏；纯未跟踪文件（构建产物、临时笔记）不拦更新。"""
    out = _git(root, ["status", "--porcelain", "--untracked-files=no"], check=False).stdout.strip()
    return bool(out)


def install_home(home: Optional[Path] = None) -> Path:
    """安装根目录：显式参数 > DEVFLOW_HOME > ~/.devflow（与 install.sh 同一约定）。"""
    if home is not None:
        return Path(home)
    return Path(os.environ.get("DEVFLOW_HOME") or (Path.home() / ".devflow"))


def _resolve_symlink(link: Path) -> Path:
    target = Path(os.readlink(link))
    if not target.is_absolute():
        target = link.parent / target
    return target


# --------------------------------------------------------------------------
# 核心流程
# --------------------------------------------------------------------------

def _warn_if_foreign_clone(root: Path, home: Path) -> None:
    """root 不在 $DEVFLOW_HOME/source 下时提醒：这是开发 clone，不是装出来的副本。"""
    expected = home / "source"
    try:
        same = expected.resolve() == root.resolve()
    except OSError:
        same = False
    if not same:
        _warn(f"这是开发 clone（{root}），不是 install.sh 装在 {expected} 的那份；照常更新这一份")


def _warn_if_path_entry_elsewhere(root: Path, home: Path) -> None:
    """PATH 上的入口指向别的 clone 时只提醒，不自动改用户的软链。"""
    link = home / "bin" / "devflow-cli"
    if not link.is_symlink():
        return
    target = _resolve_symlink(link)
    try:
        same = target.resolve() == (root / "bin" / "devflow-cli").resolve()
    except OSError:
        same = False
    if not same:
        _warn(f"PATH 上的 devflow-cli 指向另一份 clone：{target}")


def _print_check_report(root: Path, head: str, fetched: str, ref: str) -> None:
    """--check 的报告：只读。"""
    short_head = _git_out(root, ["rev-parse", "--short", head])
    short_fetched = _git_out(root, ["rev-parse", "--short", fetched])
    if head == fetched:
        print(f"已是最新 ({short_head})")
        return
    behind = _git_out(root, ["rev-list", "--count", f"{head}..{fetched}"])
    if behind == "0":
        ahead = _git_out(root, ["rev-list", "--count", f"{fetched}..{head}"])
        print(f"已是最新 ({short_head})；本地领先 origin/{ref} {ahead} 个提交")
        return
    print(f"有更新 {short_head}..{short_fetched}，{behind} 个提交")
    log = _git_out(root, ["log", "--oneline", "--max-count=10", f"{head}..{fetched}"])
    if log:
        print(log)


# --------------------------------------------------------------------------
# skill 插件这一步（委托 lib/plugin.py，与 `devflow-cli plugin update` 同一套逻辑）
# --------------------------------------------------------------------------

_NO_MARKETPLACE_NOTE = "这份 clone 里没有 .claude-plugin/marketplace.json，跳过 skill 更新"


def _skill_manager(root: Path, runner, which) -> Optional["plugins_mod.Plugins"]:
    """没有插件市场清单（单测 fixture、单文件版）时返回 None，调用方据此跳过、不碰任何客户端。"""
    if not plugins_mod.has_marketplace(root):
        return None
    return plugins_mod.Plugins(root, runner=runner, which=which)


def _remote_plugin_version(root: Path, fetched: str, manager, client) -> Optional[str]:
    """FETCH_HEAD 里该客户端 plugin.json 的 version；插件目录不在仓库里或读不到时为 None。"""
    try:
        rel = manager.plugin_dir.relative_to(root).as_posix()
    except (AttributeError, ValueError):
        return None
    for manifest_dir in (client.manifest_dir, ".claude-plugin"):
        shown = _git(root, ["show", f"{fetched}:{rel}/{manifest_dir}/plugin.json"], check=False)
        if shown.returncode != 0:
            continue
        try:
            version = json.loads(shown.stdout).get("version")
        except (json.JSONDecodeError, AttributeError):
            continue
        if version:
            return str(version)
    return None


def _print_skill_check(root: Path, fetched: str, runner, which) -> None:
    """--check 的 skill 部分：已装版本对比远端 plugin.json，只读。"""
    manager = _skill_manager(root, runner, which)
    if manager is None:
        return
    plan, failures = manager.plan_update()
    if not plan and not failures:
        print(f"skill：没有客户端装了 {manager.plugin_id}；安装用 devflow-cli plugin install")
        return
    for state, _ in plan:
        label = state.client.label
        remote = _remote_plugin_version(root, fetched, manager, state.client) or "未知"
        if remote == state.installed_version:
            print(f"skill（{label}）：已装 {state.installed_version}，与远端一致")
        else:
            print(f"skill（{label}）：已装 {state.installed_version}，远端 {remote}；devflow-cli update 会一并更新")
    manager._raise_if_failed(failures)


def _print_skill_plan(root: Path, cli_only: bool, runner, which) -> None:
    """--dry-run 的第 6 步：列出将执行的插件更新命令（只查询已装状态，不改动）。"""
    if cli_only:
        print("  6. 跳过 skill 更新（--cli-only）")
        return
    manager = _skill_manager(root, runner, which)
    if manager is None:
        print(f"  6. {_NO_MARKETPLACE_NOTE}")
        return
    plan, failures = manager.plan_update()
    if not plan and not failures:
        print(f"  6. 更新 skill：没有客户端装了 {manager.plugin_id}，跳过")
        return
    print("  6. 更新 skill（同 devflow-cli plugin update，只处理已装插件的客户端）：")
    for state, cmds in plan:
        for cmd in cmds:
            print(f"     {state.client.label}: {shlex.join(cmd)}")
    manager._raise_if_failed(failures)


def _update_skills(root: Path, cli_only: bool, runner, which) -> None:
    """CLI 更新成功后的 skill 更新；失败时说明 CLI 已经更新完，给出单独重试的命令。"""
    if cli_only:
        print(f"已跳过 skill 更新（--cli-only）。{SKILL_CHANNEL_HINT}")
        return
    errors = (plugins_mod._CLI_ERROR, _CLI_ERROR)
    try:
        if not plugins_mod.has_marketplace(root):
            print(_NO_MARKETPLACE_NOTE)
            return
        cli_entry = root / "bin" / "devflow-cli"
        print("更新 skill（同 devflow-cli plugin update）：")
        if runner is None and which is None and cli_entry.is_file():
            probe = subprocess.run(
                [sys.executable or "python3", str(cli_entry), "plugin", "update", "--if-installed"],
                cwd=str(root), text=True, capture_output=True, stdin=subprocess.DEVNULL,
                env=plugins_mod.child_env(),
            )
            if probe.stdout:
                print(probe.stdout, end="" if probe.stdout.endswith("\n") else "\n")
            if probe.returncode != 0:
                detail = (probe.stderr or probe.stdout).strip()
                if detail.startswith("error: "):
                    detail = detail[len("error: "):]
                raise _CLI_ERROR(
                    f"CLI 已更新，但 skill 更新失败：\n{detail}\n稍后可单独重试：devflow-cli plugin update"
                )
            return
        _skill_manager(root, runner, which).update(require_installed=False)
    except errors as exc:
        if str(exc).startswith("CLI 已更新"):
            raise
        raise _CLI_ERROR(
            f"CLI 已更新，但 skill 更新失败：\n{exc}\n稍后可单独重试：devflow-cli plugin update"
        )


def _print_dry_run(root: Path, ref: str, force: bool, cli_only: bool = False,
                   runner=None, which=None) -> None:
    print(f"[dry-run] 目标 ref: {ref}（工作副本 {root}）")
    print("[dry-run] 将执行：")
    print(f"  1. git fetch --tags origin {ref}")
    print("  2. 检查工作区是否干净（跟踪文件有改动即拒绝，除非 --force）")
    if current_branch(root) != ref:
        print(f"  3. git checkout {ref}（本地没有则从 origin/{ref} 新建）")
    else:
        print(f"  3. 已在 {ref} 分支，跳过 checkout")
    print(f"  4. git {'reset --hard' if force else 'merge --ff-only'} FETCH_HEAD")
    print(f"  5. 自检：python3 {root / 'bin' / 'devflow-cli'} --version")
    _print_skill_plan(root, cli_only, runner, which)


def _self_check(root: Path, rollback: str) -> None:
    """用更新后的新代码跑一次 --version；跑不起来就明确报错并给回滚命令。"""
    cli = root / "bin" / "devflow-cli"
    interpreter = sys.executable or "python3"
    probe = subprocess.run(
        [interpreter, str(cli), "--version"], cwd=str(root), text=True, capture_output=True,
        env=plugins_mod.child_env(),
    )
    if probe.returncode != 0:
        detail = plugins_mod.redact((probe.stderr or probe.stdout).strip())
        raise _CLI_ERROR(
            "更新后的 devflow-cli 跑不起来（自检 --version 失败）："
            f"{detail}\n回滚：{rollback}"
        )


def _collect_check_data(root: Path, head: str, fetched: str, ref: str, cli_only: bool, runner, which) -> dict:
    short_head = _git_out(root, ["rev-parse", "--short", head])
    short_fetched = _git_out(root, ["rev-parse", "--short", fetched])
    behind = int(_git_out(root, ["rev-list", "--count", f"{head}..{fetched}"])) if head != fetched else 0
    ahead = int(_git_out(root, ["rev-list", "--count", f"{fetched}..{head}"])) if head != fetched and behind == 0 else 0
    commits = []
    if behind > 0:
        log = _git_out(root, ["log", "--oneline", "--max-count=10", f"{head}..{fetched}"])
        commits = [line for line in log.splitlines() if line.strip()]
    skills_report = []
    skill_failures: List[str] = []
    if not cli_only:
        manager = _skill_manager(root, runner, which)
        if manager is not None:
            plan, skill_failures = manager.plan_update()
            for state, _ in plan:
                remote = _remote_plugin_version(root, fetched, manager, state.client)
                skills_report.append({
                    "agent": state.client.key,
                    "label": state.client.label,
                    "installed_version": state.installed_version,
                    "remote_version": remote,
                    "up_to_date": bool(remote and remote == state.installed_version),
                })
    return {
        "ref": ref,
        "local_version": read_version(root),
        "local_sha": short_head,
        "remote_sha": short_fetched,
        "up_to_date": behind == 0,
        "behind_commits": behind,
        "ahead_commits": ahead,
        "commits": commits,
        "skills": skills_report,
        "skill_errors": skill_failures,
    }


def perform_update(
    root: Path,
    ref: Optional[str] = None,
    check: bool = False,
    force: bool = False,
    dry_run: bool = False,
    home: Optional[Path] = None,
    cli_only: bool = False,
    as_json: bool = False,
    plugin_runner=None,
    plugin_which=None,
) -> None:
    """就地把 root 这份 clone 更新到 origin/<ref>，再默认更新已装的 skill 插件。

    - check：只报告有无更新（含已装 skill 与远端版本的对比），不改代码和已装插件；fetch 会更新远端分支记录
    - force：丢弃本地跟踪文件的改动，`git reset --hard` 到远端 ref
    - dry_run：只打印将执行的步骤（含插件更新命令），不联网、不改动
    - cli_only：只更新 CLI，跳过 skill 更新
    - as_json：配合 --check 输出结构化 JSON
    - plugin_runner / plugin_which：注入给 lib/plugin.py，单测用来隔离真实客户端

    check 与 dry_run 互斥：两者都不更新，但 check 会联网 fetch 出真实报告，
    dry_run 不联网只列步骤；同时给出直接报错，而不是让一个静默压过另一个。
    """
    if as_json and not check:
        raise _CLI_ERROR("--json on `update` requires --check")
    if check and dry_run:
        raise _CLI_ERROR("--check 与 --dry-run 互斥：--check 联网报告有无更新，--dry-run 只打印步骤；二选一")
    root = Path(root).resolve()
    if not is_git_checkout(root):
        raise _CLI_ERROR(
            f"这份 devflow-cli 不是 git checkout（{root} 下没有 .git），无法自更新；"
            "请用 install.sh 安装"
        )

    if _git(root, ["remote", "get-url", "origin"], check=False).returncode != 0:
        raise _CLI_ERROR("当前仓库未配置 origin；请先配置更新来源，再运行 devflow-cli update")

    home_dir = install_home(home)
    target_ref = ref or default_ref(root)
    _warn_if_foreign_clone(root, home_dir)

    if dry_run:
        _print_dry_run(root, target_ref, force, cli_only, plugin_runner, plugin_which)
        return

    old_version = read_version(root)
    old_sha = _git_out(root, ["rev-parse", "--short", "HEAD"])

    # --check 不改代码和已装插件，也不往本地写 tag，只取回用来比较的提交
    tags = "--no-tags" if check else "--tags"
    fetched = _git(root, ["fetch", tags, "origin", target_ref], check=False)
    if fetched.returncode != 0:
        detail = plugins_mod.redact((fetched.stderr or fetched.stdout).strip())
        raise _CLI_ERROR(
            f"拉取 origin/{target_ref} 失败（网络不通、没有访问权限，或 ref 不存在）：{detail}"
        )

    head = _git_out(root, ["rev-parse", "HEAD"])
    remote = _git_out(root, ["rev-parse", "FETCH_HEAD"])

    if check:
        # --check 是只读的，工作区脏不影响它报告，所以脏检查放在它之后。
        if as_json:
            payload = _collect_check_data(root, head, remote, target_ref, cli_only, plugin_runner, plugin_which)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if payload["skill_errors"]:
                raise _CLI_ERROR("\n".join(payload["skill_errors"]))
            return
        _print_check_report(root, head, remote, target_ref)
        if not cli_only:
            _print_skill_check(root, remote, plugin_runner, plugin_which)
        return

    if is_dirty(root) and not force:
        raise _CLI_ERROR(
            f"{root} 有未提交的改动，拒绝更新；先 `git stash`（或提交），"
            "或用 --force 丢弃本地改动后强制更新"
        )

    old_branch = current_branch(root)
    if head == remote and old_branch == target_ref:
        if force and is_dirty(root):
            # --force 承诺的是「丢弃本地改动、对齐远端」；已是最新也要兑现这一半。
            _git(root, ["reset", "--hard", remote])
            print(f"已是最新 ({old_sha})，已丢弃本地改动")
        else:
            print(f"已是最新 ({old_sha})")
        _warn_if_path_entry_elsewhere(root, home_dir)
        _update_skills(root, cli_only, plugin_runner, plugin_which)
        return

    # 切换分支后只能切回原分支；把新分支 reset 到旧分支的提交会改写它的历史。
    if old_branch == "HEAD":
        restore = ["checkout", "--detach", head]
    elif old_branch != target_ref:
        restore = ["checkout", old_branch, "--"]
    else:
        restore = ["reset", "--hard", head]
    rollback = shlex.join(["git", "-C", str(root), *restore])

    if old_branch != target_ref:
        checkout = ["checkout"] + (["--force"] if force else []) + [target_ref]
        if _git(root, checkout, check=False).returncode != 0:
            _git(root, ["checkout", "-b", target_ref, f"origin/{target_ref}"])

    if force:
        _git(root, ["reset", "--hard", remote])
    else:
        merged = _git(root, ["merge", "--ff-only", remote], check=False)
        if merged.returncode != 0:
            detail = plugins_mod.redact((merged.stderr or merged.stdout).strip())
            raise _CLI_ERROR(
                f"无法快进到 origin/{target_ref}（本地有独立提交或历史已分叉）：{detail}\n"
                "自己合并这些提交，或用 --force 丢弃本地改动强制对齐远端"
                + (f"\n回滚：{rollback}" if old_branch != target_ref else "")
            )

    _self_check(root, rollback)
    _warn_if_path_entry_elsewhere(root, home_dir)

    new_version = read_version(root)
    new_sha = _git_out(root, ["rev-parse", "--short", "HEAD"])
    print(f"devflow-cli {old_version} ({old_sha}) → {new_version} ({new_sha})")
    _update_skills(root, cli_only, plugin_runner, plugin_which)


# --------------------------------------------------------------------------
# argparse 注册
# --------------------------------------------------------------------------

def register(sub, formatter, cli_error, root: Path) -> None:
    global _CLI_ERROR
    _CLI_ERROR = cli_error

    def command_update(args) -> None:
        perform_update(
            root,
            ref=args.ref,
            check=args.check,
            force=args.force,
            dry_run=args.dry_run,
            cli_only=args.cli_only,
            as_json=args.json,
        )

    update = sub.add_parser(
        "update",
        help="就地更新这份 devflow-cli，并一并更新已装的 skill",
        description=(
            "就地更新运行中的这份 devflow-cli：fetch origin/<ref> 后快进。随后默认执行 "
            "devflow-cli plugin update，更新 Claude Code / Codex / Antigravity 里已装的 skill（--cli-only 跳过）。"
            "这是刻意的根级动词：它作用于 CLI 自身，没有名词域可挂。"
        ),
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli update                 # 更新 CLI 到当前分支的上游（无上游时采用 origin 默认分支），再更新 skill
  devflow-cli update --check         # 只看 CLI 与 skill 有没有更新，不改代码和已装插件
  devflow-cli update --cli-only      # 只更新 CLI，不动 skill
  devflow-cli update --ref dev       # 切到 dev 并更新
  devflow-cli update --force         # 丢弃本地改动，强制对齐远端
  devflow-cli update --dry-run       # 只打印将执行的步骤（含插件更新命令）

update 默认一并更新 skill；只更新 skill 用 `devflow-cli plugin update`，
查看 skill 安装状态用 `devflow-cli plugin status`。""",
    )
    # 「我想… → 跑这条」速查行，根 -h 顶部会列出。
    update.scenarios = [
        ("更新 CLI，并一并更新已装的 skill", "update"),
        ("只看有没有新版本，不改代码和已装插件", "update --check"),
    ]
    update.add_argument("--ref", help="要更新到的分支或 tag（默认：当前上游，其次 origin 默认分支）")
    update.add_argument("--check", action="store_true", help="只报告有无更新，不改代码和已装插件（会 git fetch）；不能与 --dry-run 同用")
    update.add_argument(
        "--force",
        action="store_true",
        help="越过工作区干净检查：丢弃本地改动，hard reset 到远端 ref",
    )
    update.add_argument("--dry-run", action="store_true", help="只打印将执行的步骤，不改动；不能与 --check 同用")
    update.add_argument("--cli-only", action="store_true", help="只更新 CLI，跳过 skill（插件）更新")
    update.add_argument("--json", action="store_true", help="配合 --check 输出结构化 JSON")
    update.set_defaults(func=command_update)
