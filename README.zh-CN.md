# devflow

Claude Code、Codex 和 Google Antigravity 共用 `devflow` 工作流插件。`devflow-cli` 管理这三个客户端的本机会话和插件技能。

[English](README.md)

> **注意：** `session purge` 和 `session gc` 会永久删除本机会话数据，无法恢复。请先加 `--dry-run` 预览。已在 macOS 和 Linux 上实际使用过。

## 在本地使用

在仓库根目录运行：

```sh
./bin/devflow-cli --help
./bin/devflow-cli skill validate --all
./bin/devflow-cli session list --since 7d
```

用 `session list --agent antigravity` 查看 `~/.gemini/{antigravity,antigravity-cli,antigravity-ide}` 下的会话，用 `session refresh --app antigravity` 刷新 Antigravity 会话列表。

每个命令的作用、适用场景和注意事项见 [devflow-cli 命令说明](docs/cli.zh-CN.md)。

需要在当前终端里直接输入 `devflow-cli` 时，在仓库根目录执行 `export PATH="$PWD/bin:$PATH"`。运行 `python3 build-cli.py` 可生成单文件命令 `dist/devflow-cli`，需要 Python 3.9 或更高版本。会话命令和 `skill sync` 可在仓库外运行。使用单文件版的 `skill validate`、`skill new` 和 `skill pack` 时，请在 devflow 仓库根目录运行。

## 安装

安装 `devflow-cli` 时，脚本会为检测到的 Claude Code、Codex 和 Antigravity 安装插件。通过 HTTPS 克隆仓库并运行脚本。

```sh
install_dir="$(mktemp -d "${TMPDIR:-/tmp}/devflow-install.XXXXXX")" &&
git clone https://github.com/evolvereix/devflow.git "$install_dir/devflow" &&
bash "$install_dir/devflow/install.sh"
```

`install.sh` 默认从所在仓库的 `origin` 克隆到 `~/.devflow/source`，将命令装到 `~/.devflow/bin/devflow-cli`，再执行 `devflow-cli plugin install`。Claude Code 和 Codex 将该仓库登记为市场 `evolvereix`，安装 `devflow@evolvereix`。Antigravity 通过 `agy` 直接安装仓库里的 `plugins/devflow`。如果找不到 `claude`、`codex` 和 `agy`，脚本会提示并完成 CLI 安装。只装 CLI 可加 `--no-plugin`。

日常使用：

```sh
devflow-cli doctor            # 一站式体检三端插件、个人 skill、规则与会话健康度
devflow-cli session list      # 按项目列出三端会话，带品牌色标与快捷命令面板
devflow-cli session show <ID> # 用短前缀查看单条会话详情（恢复用 session resume <ID>）
devflow-cli skill list        # 盘点三端个人 skill 与同步状态
devflow-cli update            # 一并更新 CLI 和插件；只更新 CLI 加 --cli-only
devflow-cli plugin status     # 查看三个客户端的插件安装状态和版本
devflow-cli guide             # 按使用场景速查命令；自动补全用 completion <zsh|bash|fish>
```

安装或更新后新开会话即可使用。插件覆盖方案评审、盲点自查、任务委派、中文写作润色和浏览器路由。各技能的输入和依赖见 [skills 目录](plugins/devflow/skills/)。新建或修改技能前先读 [Skill 设计规范](docs/skill-design.md)。

### 不装 CLI 时手动安装插件

**Claude Code**

```sh
claude plugin marketplace add https://github.com/evolvereix/devflow.git
claude plugin install devflow@evolvereix

# 更新
claude plugin marketplace update evolvereix
claude plugin update devflow@evolvereix
```

**Codex**

```sh
codex plugin marketplace add https://github.com/evolvereix/devflow.git
codex plugin add devflow@evolvereix

# 更新
codex plugin marketplace upgrade evolvereix
codex plugin add devflow@evolvereix
```

开发本仓库时，可把上面两个市场命令的仓库地址换成仓库根目录 `"$PWD"`，直接从工作副本安装。这样登记的 Codex 市场不支持 `marketplace upgrade`，更新时只需重跑 `codex plugin add devflow@evolvereix`。

如果已登记的 `evolvereix` 来源与 CLI 所在仓库不同，`devflow-cli plugin install` 会给出移除市场的命令。移除后重新安装即可。

**Antigravity**

在仓库根目录运行以下命令。它将插件复制到 `~/.gemini/config/plugins/devflow`，供 Antigravity 2.0、Antigravity IDE 和 `agy` 共用。更新仓库后，重跑同一命令即可替换插件并保留启用状态。

```sh
agy plugin install ./plugins/devflow
```

如果之前从 Claude Code 导入过同名插件，先运行 `agy plugin uninstall devflow`，再安装原生版本。

## 使用技能

### 调用方式

| 客户端 | 写法 | 例子 |
|---|---|---|
| Claude Code | `/devflow:<技能名> [参数]` | `/devflow:plan-review 给上传接口加重试` |
| Codex | `$<技能名> [参数]` | `$plan-review 给上传接口加重试` |
| Antigravity (`agy`) | `/devflow:<技能名> [参数]` | `/devflow:plan-review 给上传接口加重试` |

需要默认浏览器登录态、操作已有标签页、连接默认浏览器远程调试、处理原生浏览器工具故障或委派这类任务时，模型可自动加载 `browser-routing`。宿主能直接处理的公开页面和本地页面无需加载。其余 4 个技能按上表手动调用。

### 技能一览

| 技能 | 用途 | 参数 | 备注 |
|---|---|---|---|
| `plan-review` | 先调研，再出方案供评审，不改代码 | 任务描述 | |
| `delegate` | 切换为编排模式：主 Agent 只做澄清、拆解、派发和验收，几行以内的小改动可以自己改 | 任务描述 | |
| `blindspot` | 自查眼下最没把握的事和你可能遗漏的事 | 无 | |
| `polish` | 润色中文写作 | 原文或零散要点 | |
| `browser-routing` | 按页面是否需要登录选浏览器，并为 chrome-devtools-mcp 设安全规则 | 按需自动加载 | 建议在全局指令中加一行，见下方「可选配置」 |

各技能的输入和依赖见各自目录下的 `SKILL.md`。

### 可选配置

使用技能不需要改 Agent 的配置文件。下面两项可按需添加。

**让 `browser-routing` 稳定加载。** 在全局指令文件里加一行，写明何时加载；Antigravity 按下表改用 `browser-routing`：

| 客户端 | 全局指令文件 | 技能名写法 |
|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` | `devflow:browser-routing` |
| Codex | `~/.codex/AGENTS.md` | `devflow:browser-routing` |
| Antigravity | `~/.gemini/config/AGENTS.md` | `browser-routing` |

```markdown
- Load the `devflow:browser-routing` skill before you use my default browser session or an existing tab, attach remote debugging such as chrome-devtools-mcp to my browser, work around a native browser tool that failed, or delegate a browser task with any of these needs.
```

需要登录的页面默认用系统默认浏览器打开。要改用别的浏览器，在上一行前面再加一行，例如 `- Dia is my default browser and holds my signed-in sessions. For pages that need my sign-in, use Dia.`

**连接 chrome-devtools-mcp。** 只有需要让 Agent 控制你已登录的浏览器时才配置。连接方式和安全规则见 [chrome-devtools-mcp 说明](plugins/devflow/skills/browser-routing/references/chrome-devtools-mcp.md)。

`delegate` 会读取已有的全局指令和项目的 `CLAUDE.md`、`AGENTS.md`，不需要额外配置。

### 个人技能

个人技能可放在 `~/.agents/skills`，Codex 和 Antigravity 直接读取这个目录。要让 Claude Code 使用同一份技能，先运行 `devflow-cli skill sync --dry-run` 预览，再运行 `devflow-cli skill sync`，在 `~/.claude/skills` 下为每个技能建立符号链接。详见[技能同步说明](docs/cli.zh-CN.md#skill-sync)。

## 版本号

CLI 与插件使用同一份统一版本号。发版时同步修改 `lib/_version.py` 以及 `plugins/devflow/` 下 `.claude-plugin/plugin.json`、`.codex-plugin/plugin.json` 和 `.antigravity-plugin/plugin.json` 的版本；Claude Code 依赖 `plugin.json` 的版本号分发技能更新。

## 验证

`skill validate --all` 会核对三份插件清单的名称、版本和描述是否一致，校验版本号与 `lib/_version.py` 对齐，并检查技能文件。

```sh
bash -n install.sh
./bin/devflow-cli skill validate --all
python3 -m unittest discover -s tests -p 'test_*.py'
python3 build-cli.py
./dist/devflow-cli --version
```

## 许可证

基于 [Apache License 2.0](LICENSE) 发布。Copyright 2026 evolvereix.
