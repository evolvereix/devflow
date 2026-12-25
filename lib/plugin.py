"""`devflow-cli plugin` —— 管理 Claude Code、Codex 与 Antigravity 的 skill 插件。

用户只需装 CLI：install.sh 装完会调用 `plugin install`，之后 `devflow-cli update` 一并更新
CLI 与 skill。安装、查询与卸载交给各客户端自带的 plugin 命令。

市场来源是运行中这份 CLI 的仓库根目录 root（install.sh 装的就是 ~/.devflow/source）。
各客户端的更新方式如下：

- Claude Code：`marketplace update` 重新读目录，`plugin update` 按 plugin.json 的
  version 换到新版本。
- Codex：没有 `plugin update`；`marketplace upgrade` 只刷新 Git 市场，对本地目录市场直接报错
  （not configured as a Git marketplace）。本地目录市场重跑 `codex plugin add` 即可换到新版本；
  Git 市场先 upgrade 刷新快照，再 add 一次确保已装版本跟上。
- Antigravity：`agy plugin install <插件目录>` 直接安装；再次运行会替换已装副本。

市场名与插件 ID 从 root/.claude-plugin/marketplace.json 读（name 与 plugins[0].name）。
外部命令统一走可注入的 runner，单测用假 runner 驱动，不碰真实客户端。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

# 宿主（bin/devflow-cli）注入的错误类型，保证 `error: ...` 出错口径一致。
_CLI_ERROR = RuntimeError

MARKETPLACE_PARTS = (".claude-plugin", "marketplace.json")

# runner(cmd) -> CompletedProcess（text=True，stdout / stderr 分开）；which(name) -> 路径或 None。
Runner = Callable[[List[str]], subprocess.CompletedProcess]
Which = Callable[[str], Optional[str]]


DEFAULT_PLUGIN_TIMEOUT = 30.0


# 客户端的 marketplace/plugin JSON 里，source 字段可能是带凭据的 URL。
# 这些值只用于诊断，命令本身仍使用原始值。查询参数按名称过滤，大小写不敏感，
# 同时覆盖对象存储的签名链接。
_SENSITIVE_SOURCE_QUERY_KEYS = {
    "access_token", "api_key", "apikey", "auth", "authorization", "credential",
    "key", "password", "passwd", "pass", "pwd", "secret", "token", "sig", "signature",
    "awsaccesskeyid", "googleaccessid", "key_pair_id", "policy",
}

def _sensitive_query_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return normalized in _SENSITIVE_SOURCE_QUERY_KEYS or normalized.endswith(
        ("_sig", "_signature", "_credential")
    ) or any(marker in normalized for marker in ("token", "password", "passwd", "secret"))


_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s]+@", re.IGNORECASE)
_QUERY_VALUE_RE = re.compile(r"""([?&])([^?&=\s"']+)=([^&\s"']*)""")
_SECRET_VALUE_RE = re.compile(
    r"""((?:token|password|passwd|secret|api[_-]?key|auth|authorization|signature|\bsig|credential)["']?[ \t]*[=:][ \t]*["']?"""
    r"""(?:(?:bearer|basic|token)[ \t]+)?)[^&\s"',;}]+""",
    re.IGNORECASE,
)


def redact(text: str) -> str:
    """去掉外部命令输出里的凭据：URL 里的账号密码，以及 token、password 等字段的值。"""
    text = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    text = _QUERY_VALUE_RE.sub(
        lambda m: f"{m[1]}{m[2]}=[REDACTED]" if _sensitive_query_key(unquote_plus(m[2])) else m[0],
        text,
    )
    return _SECRET_VALUE_RE.sub(r"\1[REDACTED]", text)


def _safe_source(value: object) -> str:
    """Return a source suitable for diagnostic output, with URL credentials removed."""
    text = str(value)
    try:
        parsed = urlsplit(text)
    except ValueError:
        return redact(text)
    if not parsed.netloc:
        return redact(text)
    try:
        hostname = parsed.hostname or ""
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        netloc = hostname
        if parsed.port is not None:
            netloc += f":{parsed.port}"
    except ValueError:
        # Invalid ports are still safer without the original userinfo.
        netloc = parsed.netloc.rsplit("@", 1)[-1]
    query = urlencode(
        [(key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
         if not _sensitive_query_key(key)]
    )
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))


def _plugin_timeout() -> float:
    raw = os.environ.get("DEVFLOW_PLUGIN_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_PLUGIN_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        raise _CLI_ERROR(f"DEVFLOW_PLUGIN_TIMEOUT 无效（{raw!r}）：应为正数秒") from None
    if value <= 0:
        raise _CLI_ERROR(f"DEVFLOW_PLUGIN_TIMEOUT 无效（{raw!r}）：应为正数秒")
    return value


# git hook、`git rebase --exec` 等会带着这些变量；子进程里的 git 会因此改去操作外层仓库。
# 不清 GIT_CONFIG_* 和 GIT_SSH_* 等：那是用户给的配置，不指定仓库位置。
_GIT_LOCATION_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE",
)


def child_env() -> dict:
    """子进程环境：去掉会让 git 指向别的仓库的变量，其余照旧。"""
    return {key: value for key, value in os.environ.items() if key not in _GIT_LOCATION_VARS}


def default_runner(cmd: List[str]) -> subprocess.CompletedProcess:
    """真实执行外部命令；stdin 接 /dev/null，避免客户端在非交互环境里等输入。"""
    timeout = _plugin_timeout()
    try:
        return subprocess.run(
            cmd, text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
            env=child_env(),
        )
    except subprocess.TimeoutExpired:
        raise _CLI_ERROR(f"`{shlex.join(cmd)}` 超时（>{timeout:g}s 未返回）") from None
    except OSError as exc:
        raise _CLI_ERROR(f"无法执行 `{shlex.join(cmd)}`：{exc}")


@dataclass(frozen=True)
class Client:
    key: str           # 也是 --agent 的取值
    label: str         # 给人看的名字
    binary: str        # PATH 上的可执行文件
    manifest_dir: str  # 插件目录里该客户端的清单目录
    uses_marketplace: bool = True


CLAUDE = Client("claude", "Claude Code", "claude", ".claude-plugin")
CODEX = Client("codex", "Codex", "codex", ".codex-plugin")
ANTIGRAVITY = Client("antigravity", "Antigravity", "agy", ".antigravity-plugin", uses_marketplace=False)
CLIENTS = (CLAUDE, CODEX, ANTIGRAVITY)

# 这些市场类型的来源是本机路径，可以和 root 比较是否同一个目录。
_LOCAL_KINDS = {"directory", "local", "file"}


@dataclass
class ClientState:
    """一个客户端的现状；查询一次得到，install / status / update / uninstall 共用。"""

    client: Client
    path: Optional[str] = None                # 可执行文件路径；None = 未检测到
    market_source: Optional[str] = None       # None = 市场未登记
    market_kind: Optional[str] = None         # directory / local / git / github …
    source_is_root: bool = False
    installed_version: Optional[str] = None   # None = 插件未安装
    enabled: Optional[bool] = None
    plugin_source: Optional[str] = None
    # Claude Code：插件还装在哪些 user 以外的 scope（project / local）
    other_scopes: Tuple[str, ...] = ()

    @property
    def detected(self) -> bool:
        return self.path is not None

    @property
    def installed(self) -> bool:
        return self.installed_version is not None


def has_marketplace(root: Path) -> bool:
    return Path(root).joinpath(*MARKETPLACE_PARTS).is_file()


def _same_dir(a: str, b: Path) -> bool:
    try:
        return Path(a).expanduser().resolve() == Path(b).resolve()
    except (OSError, RuntimeError):
        return False


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


class Plugins:
    """围绕一份仓库根目录 root 的插件编排；runner / which 可注入，方便单测。"""

    def __init__(self, root: Path, runner: Optional[Runner] = None, which: Optional[Which] = None):
        self.root = Path(root).resolve()
        self.runner = runner or default_runner
        self.which = which or shutil.which
        manifest = self.root.joinpath(*MARKETPLACE_PARTS)
        if not manifest.is_file():
            raise _CLI_ERROR(
                f"{self.root} 下没有 .claude-plugin/marketplace.json，plugin 命令要从 devflow 源码仓库运行"
                "（install.sh 装的 ~/.devflow/source，或开发 clone）。单文件版 devflow-cli 不带插件："
                "改用 install.sh 安装，或手动 `claude plugin marketplace add <仓库地址>`"
            )
        data = _read_json(manifest)
        plugins = data.get("plugins") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not data.get("name") or not plugins or not plugins[0].get("name"):
            raise _CLI_ERROR(f"{manifest} 缺少市场 name 或 plugins[0].name，无法确定要装的插件")
        self.marketplace = str(data["name"])
        self.plugin = str(plugins[0]["name"])
        source = plugins[0].get("source")
        # 只有相对路径来源能在本仓库里找到 plugin.json；其它来源（URL 等）版本记为未知。
        self.plugin_dir = (self.root / source).resolve() if isinstance(source, str) else None

    @property
    def plugin_id(self) -> str:
        return f"{self.plugin}@{self.marketplace}"

    def _plugin_name(self, client: Client) -> str:
        return self.plugin_id if client.uses_marketplace else self.plugin

    # ------------------------------------------------------------------
    # 外部命令
    # ------------------------------------------------------------------

    def _run(self, cmd: List[str]) -> subprocess.CompletedProcess:
        completed = self.runner(cmd)
        if completed.returncode != 0:
            detail = "\n".join(
                part.strip() for part in (completed.stdout, completed.stderr) if part and part.strip()
            )
            raise _CLI_ERROR(
                f"`{shlex.join(cmd)}` 失败（exit {completed.returncode}）：\n{redact(detail) or '（无输出）'}"
            )
        return completed

    def _json(self, cmd: List[str]):
        stdout = self._run(cmd).stdout or ""
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            pass
        # 个别版本会在 JSON 前多打几行提示：从第一处 [ 或 { 开始再试一次。
        starts = [i for i in (stdout.find("["), stdout.find("{")) if i >= 0]
        if starts:
            try:
                return json.loads(stdout[min(starts):])
            except json.JSONDecodeError:
                pass
        raise _CLI_ERROR(f"`{shlex.join(cmd)}` 的输出不是 JSON：\n{redact(stdout.strip()) or '（无输出）'}")

    # ------------------------------------------------------------------
    # 各客户端的命令与查询
    # ------------------------------------------------------------------

    def add_cmd(self, client: Client) -> List[str]:
        return [client.binary, "plugin", "marketplace", "add", str(self.root)]

    def install_cmd(self, client: Client) -> List[str]:
        if not client.uses_marketplace:
            if self.plugin_dir is None or not self.plugin_dir.is_dir():
                raise _CLI_ERROR(f"{client.label} 安装或更新需要本地插件目录，请检查 marketplace.json 中的插件 source")
            return [client.binary, "plugin", "install", str(self.plugin_dir)]
        verb = "install" if client is CLAUDE else "add"
        return [client.binary, "plugin", verb, self.plugin_id]

    def uninstall_cmd(self, client: Client) -> List[str]:
        verb = "remove" if client is CODEX else "uninstall"
        return [client.binary, "plugin", verb, self._plugin_name(client)]

    def remove_market_cmd(self, client: Client) -> List[str]:
        return [client.binary, "plugin", "marketplace", "remove", self.marketplace]

    def update_cmds(self, state: ClientState) -> List[List[str]]:
        client = state.client
        if not client.uses_marketplace:
            return [self.install_cmd(client)]
        if client is CLAUDE:
            return [
                [client.binary, "plugin", "marketplace", "update", self.marketplace],
                [client.binary, "plugin", "update", self.plugin_id],
            ]
        # Codex：本地目录市场 upgrade 会报错，重跑 add 即换到新版本；Git 市场先刷新快照。
        if state.market_kind in _LOCAL_KINDS:
            return [self.install_cmd(client)]
        return [
            [client.binary, "plugin", "marketplace", "upgrade", self.marketplace],
            self.install_cmd(client),
        ]

    def repo_version(self, client: Client) -> Optional[str]:
        """仓库里该客户端清单的 version；读不到退回 .claude-plugin/plugin.json。"""
        if self.plugin_dir is None:
            return None
        for manifest_dir in (client.manifest_dir, CLAUDE.manifest_dir):
            data = _read_json(self.plugin_dir / manifest_dir / "plugin.json")
            if isinstance(data, dict) and data.get("version"):
                return str(data["version"])
        return None

    def query(self, client: Client) -> ClientState:
        state = ClientState(client, path=self.which(client.binary))
        if not state.detected:
            return state
        if not client.uses_marketplace:
            installed = self._json([client.binary, "plugin", "list", "--json"])
            for entry in installed if isinstance(installed, list) else []:
                if isinstance(entry, dict) and entry.get("name") == self.plugin:
                    state.installed_version = str(entry.get("version") or "unknown")
                    state.enabled = entry.get("enabled")
                    state.plugin_source = entry.get("source")
                    break
            return state
        markets = self._json([client.binary, "plugin", "marketplace", "list", "--json"])
        entries = markets.get("marketplaces", []) if isinstance(markets, dict) else markets
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict) or entry.get("name") != self.marketplace:
                continue
            if client is CLAUDE:
                state.market_kind = entry.get("source")
                state.market_source = (
                    entry.get("path") or entry.get("url") or entry.get("repo")
                    or entry.get("installLocation") or "?"
                )
            else:
                info = entry.get("marketplaceSource") or {}
                state.market_kind = info.get("sourceType")
                state.market_source = info.get("source") or entry.get("root") or "?"
            break
        if client is CLAUDE:
            installed = self._json([client.binary, "plugin", "list", "--json"])
            # 同一插件可能装在多个 scope。安装、更新和卸载命令都只作用于 user scope，
            # 只装在 project / local scope 时按未安装处理。旧版客户端不报告 scope。
            everywhere = [
                p for p in (installed if isinstance(installed, list) else [])
                if isinstance(p, dict) and p.get("id") == self.plugin_id
            ]
            matches = [p for p in everywhere if p.get("scope") in (None, "user")]
            state.other_scopes = tuple(sorted({str(p["scope"]) for p in everywhere if p not in matches}))
            if matches:
                state.installed_version = str(matches[0].get("version") or "unknown")
                state.enabled = matches[0].get("enabled")
        else:
            listed = self._json([client.binary, "plugin", "list", "--marketplace", self.marketplace, "--json"])
            installed = listed.get("installed", []) if isinstance(listed, dict) else []
            for item in installed:
                if isinstance(item, dict) and item.get("pluginId") == self.plugin_id and item.get("installed", True):
                    state.installed_version = str(item.get("version") or "unknown")
                    state.enabled = item.get("enabled")
                    break
        if state.market_source is not None and state.market_kind in _LOCAL_KINDS:
            state.source_is_root = _same_dir(state.market_source, self.root)
        return state

    # ------------------------------------------------------------------
    # 选择客户端
    # ------------------------------------------------------------------

    def select(self, wanted: Sequence[str] = ()) -> List[Tuple[Client, str]]:
        """wanted 为空：本机检测到的全部；否则只取指定的，未检测到的直接报错。"""
        if wanted:
            chosen = []
            for client in CLIENTS:
                if client.key not in wanted:
                    continue
                path = self.which(client.binary)
                if path is None:
                    raise _CLI_ERROR(f"指定了 --agent {client.key}，但 PATH 里没有 {client.binary}")
                chosen.append((client, path))
            return chosen
        chosen = [(c, p) for c in CLIENTS for p in [self.which(c.binary)] if p is not None]
        if not chosen:
            raise _CLI_ERROR(
                "PATH 里未检测到 claude、codex 或 agy：先装 Claude Code、Codex 或 Antigravity，"
                "再运行 devflow-cli plugin install"
            )
        return chosen

    # ------------------------------------------------------------------
    # 子命令
    # ------------------------------------------------------------------

    @staticmethod
    def _raise_if_failed(failures: List[str]) -> None:
        if failures:
            raise _CLI_ERROR("\n".join(failures))

    def install(self, wanted: Sequence[str] = ()) -> None:
        failures: List[str] = []
        changed = False
        for client, _ in self.select(wanted):
            try:
                changed |= self._install_one(client)
            except _CLI_ERROR as exc:
                failures.append(f"{client.label}：{exc}")
        if changed:
            print("新开会话后生效。")
        self._raise_if_failed(failures)

    def _check_antigravity_source(self, state: ClientState) -> None:
        if state.installed and state.plugin_source not in (None, "antigravity"):
            raise _CLI_ERROR(
                f"{self.plugin} 已从 {_safe_source(state.plugin_source)} 安装；请先运行 "
                f"{state.client.binary} plugin uninstall {self.plugin}，再运行 devflow-cli plugin install"
            )

    def _install_one(self, client: Client) -> bool:
        label = client.label
        state = self.query(client)
        cmd = self.install_cmd(client)
        if not client.uses_marketplace:
            self._check_antigravity_source(state)
        elif state.market_source is None:
            self._run(self.add_cmd(client))
            print(f"{label}：已登记市场 {self.marketplace} → {self.root}")
        elif state.source_is_root:
            print(f"{label}：市场 {self.marketplace} 已登记（来源相同），跳过")
        else:
            raise _CLI_ERROR(
                f"已登记同名市场 {self.marketplace}，来源是 {_safe_source(state.market_source)}，不是 {self.root}；"
                f"确认不再需要后先移除：{client.binary} plugin marketplace remove {self.marketplace}，"
                "再重跑 devflow-cli plugin install"
            )
        name = self._plugin_name(client)
        if state.installed:
            print(f"{label}：{name} 已安装（{state.installed_version}），跳过；更新用 devflow-cli plugin update")
            return False
        self._run(cmd)
        version = self.query(client).installed_version or "unknown"
        print(f"{label}：已安装 {name}（{version}）")
        return True

    def status_data(self) -> Tuple[dict, List[str]]:
        """返回结构化状态数据及失败列表（供 `plugin status --json` 与 `doctor` 共用）。"""
        where = self.plugin_dir if self.plugin_dir is not None else self.root
        clients_data = []
        failures: List[str] = []
        for client in CLIENTS:
            repo = self.repo_version(client)
            entry = {
                "agent": client.key,
                "label": client.label,
                "binary": client.binary,
                "detected": False,
                "path": None,
                "installed": False,
                "installed_version": None,
                "repo_version": repo,
                "up_to_date": False,
                "enabled": None,
                "plugin_name": self._plugin_name(client),
                "uses_marketplace": client.uses_marketplace,
                "market_registered": False,
                "market_kind": None,
                "market_source": None,
                "source_is_root": False,
                "plugin_source": None,
                "source_conflict": False,
                "other_scopes": [],
                "error": None,
            }
            try:
                state = self.query(client)
                entry["detected"] = state.detected
                entry["path"] = state.path
                entry["installed"] = state.installed
                entry["installed_version"] = state.installed_version
                entry["up_to_date"] = bool(state.installed and repo is not None and state.installed_version == repo)
                entry["enabled"] = state.enabled
                entry["market_registered"] = state.market_source is not None
                entry["market_kind"] = state.market_kind
                entry["market_source"] = _safe_source(state.market_source) if state.market_source is not None else None
                entry["source_is_root"] = state.source_is_root
                entry["plugin_source"] = _safe_source(state.plugin_source) if state.plugin_source is not None else None
                entry["other_scopes"] = list(state.other_scopes)
                if not client.uses_marketplace:
                    entry["source_conflict"] = bool(
                        state.installed and state.plugin_source not in (None, "antigravity")
                    )
                else:
                    entry["source_conflict"] = bool(
                        state.market_source is not None and not state.source_is_root
                    )
            except _CLI_ERROR as exc:
                entry["error"] = str(exc)
                failures.append(f"{client.label}：{exc}")
            clients_data.append(entry)
        return {
            "plugin_id": self.plugin_id,
            "marketplace": self.marketplace,
            "plugin": self.plugin,
            "repo_path": str(where),
            "clients": clients_data,
        }, failures

    def status(self, *, as_json: bool = False) -> None:
        if as_json:
            payload, failures = self.status_data()
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            self._raise_if_failed(failures)
            return
        where = self.plugin_dir if self.plugin_dir is not None else self.root
        print(f"{self.plugin_id}  仓库 {where}")
        failures: List[str] = []
        for client in CLIENTS:
            try:
                self._print_status(self.query(client))
            except _CLI_ERROR as exc:
                print(f"{client.label}：查询失败")
                failures.append(f"{client.label}：{exc}")
        self._raise_if_failed(failures)

    def _print_status(self, state: ClientState) -> None:
        client = state.client
        if not state.detected:
            print(f"{client.label}：未检测到（PATH 里没有 {client.binary}）")
            return
        print(f"{client.label}：{state.path}")
        if not client.uses_marketplace:
            if state.installed and state.plugin_source not in (None, "antigravity"):
                print(f"  提示：插件来源是 {_safe_source(state.plugin_source)}；Antigravity 原生安装的来源为 antigravity")
        elif state.market_source is None:
            print(f"  市场 {self.marketplace}：未登记")
        else:
            print(f"  市场 {self.marketplace}：已登记，来源 {_safe_source(state.market_source)}")
            if not state.source_is_root:
                print(
                    f"  提示：来源不是本仓库 {self.root}；plugin update 仍按该来源更新。"
                    f"要改用本仓库：{client.binary} plugin marketplace remove {self.marketplace}"
                    " 后运行 devflow-cli plugin install"
                )
        repo = self.repo_version(client) or "未知"
        name = self._plugin_name(client)
        if not state.installed:
            print(f"  插件 {name}：未安装（仓库 {repo}）；安装用 devflow-cli plugin install")
            return
        disabled = "，已禁用" if state.enabled is False else ""
        if state.installed_version == repo:
            print(f"  插件 {name}：已安装 {state.installed_version}{disabled}，与仓库一致")
        else:
            print(
                f"  插件 {name}：已安装 {state.installed_version}{disabled}，仓库为 {repo}；"
                "运行 devflow-cli plugin update"
            )

    def plan_update(self) -> Tuple[List[Tuple[ClientState, List[List[str]]]], List[str]]:
        """（检测到且已装插件的客户端各自要跑的更新命令，查询失败的客户端）；只查询，不改动。"""
        plan = []
        failures: List[str] = []
        for client in CLIENTS:
            try:
                state = self.query(client)
                if state.installed:
                    plan.append((state, self.update_cmds(state)))
            except _CLI_ERROR as exc:
                failures.append(f"{client.label}：{exc}")
        return plan, failures

    def update(self, require_installed: bool = True) -> None:
        """只更新已装插件的客户端。require_installed=False 时（update 顺带调用）一个都没装只提示。"""
        plan, failures = self.plan_update()
        if not plan:
            self._raise_if_failed(failures)
            message = f"没有客户端装了 {self.plugin_id}；安装用 devflow-cli plugin install"
            if require_installed:
                raise _CLI_ERROR(message)
            print(f"skill：{message}，跳过")
            return
        changed = False
        for state, cmds in plan:
            label = state.client.label
            name = self._plugin_name(state.client)
            try:
                if not state.client.uses_marketplace:
                    self._check_antigravity_source(state)
                for cmd in cmds:
                    self._run(cmd)
                after = self.query(state.client).installed_version or "unknown"
            except _CLI_ERROR as exc:
                failures.append(f"{label}：{exc}")
                continue
            repo = self.repo_version(state.client)
            behind = repo is not None and after != repo
            from_repo = state.source_is_root or not state.client.uses_marketplace
            if after != state.installed_version:
                changed = True
                print(f"{label}：{name} {state.installed_version} → {after}")
            elif not behind:
                print(f"{label}：{name} 已是最新（{after}）")
            elif not from_repo:
                print(f"{label}：{name} 仍是 {after}，本仓库为 {repo}；市场来源不是本仓库，按该来源更新")
            if behind and from_repo:
                failures.append(f"{label}：更新命令已执行，但 {name} 是 {after}，仓库为 {repo}")
        if changed:
            print("新开会话后生效。")
        self._raise_if_failed(failures)

    def uninstall(self, wanted: Sequence[str] = ()) -> None:
        failures: List[str] = []
        for client, _ in self.select(wanted):
            try:
                self._uninstall_one(client)
            except _CLI_ERROR as exc:
                failures.append(f"{client.label}：{exc}")
        self._raise_if_failed(failures)

    def _uninstall_one(self, client: Client) -> None:
        label = client.label
        state = self.query(client)
        name = self._plugin_name(client)
        if state.installed:
            self._run(self.uninstall_cmd(client))
            print(f"{label}：已卸载 {name}")
        else:
            print(f"{label}：{name} 未安装，跳过")
        if not client.uses_marketplace:
            return
        if state.market_source is None:
            print(f"{label}：市场 {self.marketplace} 未登记，跳过")
        elif state.other_scopes:
            print(
                f"{label}：保留市场 {self.marketplace}，{name} 还装在 {' / '.join(state.other_scopes)} scope"
            )
        elif state.source_is_root:
            self._run(self.remove_market_cmd(client))
            print(f"{label}：已移除市场 {self.marketplace}（来源 {_safe_source(state.market_source)}）")
        else:
            print(
                f"{label}：保留同名市场 {self.marketplace}，来源是 {_safe_source(state.market_source)}，不是本仓库；"
                f"确认不再需要时手动移除：{shlex.join(self.remove_market_cmd(client))}"
            )


# --------------------------------------------------------------------------
# argparse 注册
# --------------------------------------------------------------------------

def _wanted(args) -> List[str]:
    return args.agent or []


def _add_agent_option(parser, help_text: str) -> None:
    keys = [c.key for c in CLIENTS]
    parser.add_argument(
        "--agent", action="append", choices=keys, metavar="AGENT",
        help=f"{help_text}。可重复；取值：{' / '.join(keys)}",
    )


def register(sub, formatter, cli_error, root: Path, runner: Optional[Runner] = None,
             which: Optional[Which] = None) -> None:
    global _CLI_ERROR
    _CLI_ERROR = cli_error

    # Plugins 在命令执行时才构造：注册阶段不读文件，-h 在单文件版里也能看。
    def manager() -> Plugins:
        return Plugins(root, runner=runner, which=which)

    domain = sub.add_parser(
        "plugin",
        help="管理 Claude Code / Codex / Antigravity 的 skill 插件",
        description="用本机 claude、codex 或 agy 的 plugin 命令安装、查询、更新和卸载本仓库的 skill 插件。",
        formatter_class=formatter,
        add_help=False,  # 域级 -h 由宿主 bin/devflow-cli 统一挂载（场景速查版式）
    )
    # 「我想… → 跑这条」速查行，根 -h 与 `devflow-cli plugin -h` 顶部都会列出。
    domain.scenarios = [
        ("把 skill 装进 Claude Code、Codex 和 Antigravity", "plugin install"),
        ("看 skill 装没装、版本是否最新", "plugin status"),
        ("只更新 skill，不动 CLI", "plugin update"),
    ]
    domain.domain_examples = [
        ("devflow-cli plugin status", "查看三端插件安装状态、来源与版本"),
        ("devflow-cli plugin install", "向已检测到的全部客户端安装插件"),
        ("devflow-cli plugin update", "只更新已装插件，不动 CLI"),
        ("devflow-cli plugin uninstall --agent codex", "从指定客户端卸载插件"),
    ]
    # 不强制子命令：只输入 `devflow-cli plugin` 时由宿主显示本域帮助。
    plugin_sub = domain.add_subparsers(dest="plugin_command")

    install = plugin_sub.add_parser(
        "install",
        help="安装插件（默认装进本机检测到的全部客户端）",
        description=(
            "Claude Code 和 Codex 将本仓库登记为市场并安装插件。Antigravity 直接安装本地插件目录。"
            "重复运行会跳过已装插件；发现来源冲突时提示移除命令。"
        ),
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli plugin install                  # 装进本机检测到的全部客户端
  devflow-cli plugin install --agent claude   # 只装 Claude Code
  devflow-cli plugin install --agent codex    # 只装 Codex
  devflow-cli plugin install --agent antigravity  # 只装 Antigravity""",
    )
    _add_agent_option(install, "只处理这个客户端；不给则处理本机检测到的全部")
    install.set_defaults(func=lambda args: manager().install(_wanted(args)))

    status = plugin_sub.add_parser(
        "status",
        help="查看各客户端的安装状态、插件来源与版本",
        description="显示各客户端的检测结果、安装状态及仓库版本。Claude Code 和 Codex 还会显示市场登记及来源。",
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli plugin status
  devflow-cli plugin status --json""",
    )
    status.add_argument("--json", action="store_true", help="输出结构化 JSON")
    status.set_defaults(func=lambda args: manager().status(as_json=args.json))

    update = plugin_sub.add_parser(
        "update",
        help="更新已装插件的客户端（devflow-cli update 默认会顺带执行）",
        description=(
            "只处理已装插件的客户端。Claude Code：marketplace update + plugin update；"
            "Codex 没有 plugin update：本地目录市场重跑 plugin add，Git 市场先 marketplace upgrade 再 plugin add。"
            "Antigravity 重新安装本地插件目录。"
            "devflow-cli update 在 CLI 更新成功后默认会执行这一步。"
        ),
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli plugin update             # 只更新 skill
  devflow-cli update                    # 更新 CLI，并一并更新 skill""",
    )
    update.add_argument("--if-installed", action="store_true", help=argparse.SUPPRESS)
    update.set_defaults(func=lambda args: manager().update(require_installed=not args.if_installed))

    uninstall = plugin_sub.add_parser(
        "uninstall",
        help="卸载插件（默认处理本机检测到的全部客户端）",
        description="卸载插件。Claude Code 和 Codex 还会移除来源是本仓库的市场登记，其他来源的同名市场保留。未装 / 未登记的部分跳过。",
        formatter_class=formatter,
        epilog="""示例：
  devflow-cli plugin uninstall                # 从本机检测到的全部客户端卸载
  devflow-cli plugin uninstall --agent codex  # 只从 Codex 卸载""",
    )
    _add_agent_option(uninstall, "只处理这个客户端；不给则处理本机检测到的全部")
    uninstall.set_defaults(func=lambda args: manager().uninstall(_wanted(args)))
