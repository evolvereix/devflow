# devflow-cli 命令说明

`devflow-cli` 管理本机 Claude Code、Codex 和 Google Antigravity 的会话，为这三个客户端安装和更新 `devflow` 插件，也可更新自身和维护仓库里的技能。完整参数见 `devflow-cli <命令> -h`。

[English](cli.md) · [返回 README](../README.zh-CN.md)

## 命令一览

| 命令 | 作用 | 会改动什么 |
| --- | --- | --- |
| [`session list`](#session-list) | 按项目或 Agent 列出本机会话（带品牌色标与「快捷命令」面板） | 只读 |
| [`session show`](#session-show) | 查看单条会话完整详情（支持短前缀 ID） | 只读 |
| [`session resume`](#session-resume) | 一键恢复会话（自动匹配客户端、工作目录和 Codex profile；`--dry-run` 支持 `--json`） | 启动对应客户端 |
| [`session purge`](#session-purge) | 永久删除会话及其本机残留（`--dry-run` 支持 `--json`） | 删除文件和数据库记录，不可恢复 |
| [`session gc`](#session-gc) | 回收已无主的会话残留和过期缓存（`--dry-run` 支持 `--json`） | 删除文件和数据库记录，不可恢复 |
| [`session set-provider`](#session-set-provider) | 改写 Codex 会话保存的模型服务商 | 改写 Codex 会话记录 |
| [`session refresh`](#session-refresh) | 让桌面应用的会话列表与真相源对齐 | 只清理桌面应用的缓存 |
| [`plugin install`](#plugin-install) | 把插件装进检测到的客户端 | 安装插件，Claude Code 和 Codex 还会登记市场 |
| [`plugin status`](#plugin-status) | 查看插件安装状态和版本（支持 `--json`） | 只读 |
| [`plugin update`](#plugin-update) | 把已装插件更新到仓库里的版本 | 更新已装插件 |
| [`plugin uninstall`](#plugin-uninstall) | 从客户端卸载插件 | 卸载插件，Claude Code 和 Codex 还会移除来源是本仓库的市场登记 |
| [`skill list`](#skill-list) | 盘点三端可见的个人 skill、同步状态与冲突（支持 `--json`） | 只读 |
| [`skill sync`](#skill-sync) | 让 Claude Code 使用共享的个人技能（支持 `--json`） | 创建技能链接，移除已失效的受管链接 |
| [`doctor`](#doctor) | 一站式健康体检：插件、个人 skill、全局规则与会话磁盘健康度（支持 `--json` / `--strict`） | 只读 |
| [`update`](#update更新-cli) | 更新 CLI 自身，默认一并更新插件（`--check` 支持 `--json`） | 快进 CLI 所在的 git 仓库，再更新插件 |
| [`repo validate`](#repo-与仓库维护) | 校验 skill 目录与三端插件清单（兼容 `skill validate`，支持 `--json`） | 只读 |
| [`repo new`](#repo-与仓库维护) | 从模板新建 skill（兼容 `skill new`） | 在仓库里新建目录 |
| [`repo pack`](#repo-与仓库维护) | 把 skill 打包给不装插件的人（兼容 `skill pack`） | 在 `dist/skills/` 写压缩包 |
| `guide [DOMAIN]` | 按使用场景速查常用命令（“我想… → 跑这条”） | 只读 |
| `completion <SHELL>` | 生成 `zsh` / `bash` / `fish` 自动补全脚本 | 只读 |
| `help [CMD...]` | 查看任意命令或子命令帮助 | 只读 |

帮助采用三层渐进式结构：`devflow-cli --help` 列出全部一级命令，`devflow-cli <domain> --help` 列出该域全部子命令与精选示例，`devflow-cli <domain> <cmd> --help` 列出分组参数；按场景查命令用 `devflow-cli guide`。输错命令名或选项值时自动给出拼写纠错建议；任意位置加 `--no-color` 可关闭彩色输出；管道提前关闭（如 `| head`）静默退出不报错。

## 通用约定

**选择客户端。** `session list`、`session gc`、`plugin install` 和 `plugin uninstall` 可用 `--agent claude`、`--agent codex` 或 `--agent antigravity` 指定客户端，重复给出可同时选多个（`--agent claude --agent codex`）。`session purge` 会永久删除会话，一条命令只接受一个 Agent。安装与卸载默认处理检测到的全部客户端。`plugin status` 始终列出各客户端，`plugin update` 更新所有已安装该插件的客户端。

**筛选会话。** `session list`、`session purge`、`session set-provider` 共用以下条件，可以组合使用：

| 参数 | 含义 |
| --- | --- |
| `--project NAME_OR_PATH` | `session list` 显示的项目名或完整根路径，精确匹配；同名项目有多个时要给完整路径。可重复给多个（`--project A --project B`），选中属于任一项目的会话；不支持逗号分隔 |
| `--profile PROFILE` | `session list` 显示的 profile 名，精确匹配；没有 profile 的会话用 `-` 选 |
| `--provider PROVIDER` | Codex 会话保存的模型服务商，精确匹配，例如 `openai`；在 `set-provider` 里叫 `--from-provider`，因为那里的 `--provider` 是改写目标 |
| `--visibility VISIBILITY` | 按可见性筛选，取值见下表 |
| `--since AGE` | 只看最近 `Nd`、`Nh` 或 `Nm` 内更新过的会话，例如 `7d` |
| `--older-than AGE` | 只看超过 `Nd`、`Nh` 或 `Nm` 未更新的旧会话，例如 `30d` |
| `-q`, `--query TEXT` | 按标题、首尾预览、路径或会话 ID 模糊筛选（不区分大小写） |
| `--limit N` | 每个 Agent 最多取 N 个，最新的优先 |

**短 ID 前缀。** `session show` 与 `session resume` 支持至少 4 位十六进制唯一短前缀；破坏性/写入命令（`session purge`、`session set-provider`、`--keep`）要求至少 8 位唯一短前缀，任一候选存储不可读时拒绝前缀匹配（fail-closed），通过短前缀执行 `purge` 会打印完整匹配 ID 并要求确认。

**profile 与 provider。** profile 是启动 Codex 时用的配置（`~/.codex/<name>.config.toml`），来自会话记录、运行中进程的 `--profile` 参数，或按 provider 唯一推断；都没有时显示 `-`。provider 是会话里保存的模型服务商名，只有 Codex 会话有。两者分开显示，`openai` 是 provider，不是 profile。

**会话可见性。** `--visibility` 支持 `cli` / `desktop` / `cloud` / `desktop-deleted`（同时兼容旧取值 `local-only` / `desktop+local` / `cloud+local`）：

| 显示标签 | `--visibility` 取值 | 含义 |
| --- | --- | --- |
| `CLI` | `cli`（`local-only`） | 只在本机 CLI 可见，桌面应用的列表里看不到 |
| `Desktop` | `desktop`（`desktop+local`） | 桌面应用的列表里可见，本地同时保留会话 |
| `Cloud` | `cloud`（`cloud+local`） | Codex 会话，已同步到 ChatGPT 云端 |
| `desktop-deleted` | `desktop-deleted` | Claude 会话，已在 Claude Desktop 里删除，但 CLI 转录仍在磁盘上 |

可见性来自本机缓存，`local-only` 不代表实时查过云端。

**删除前先预览。** `session purge` 和 `session gc` 都会立即删除且不可恢复，先加 `--dry-run` 看会动哪些。批量删除时（`purge --agent` 不带 id、`--all`、`--desktop-deleted`），在终端里会先显示数量再问 `[y/N]`；在脚本或管道里没有终端可问，必须加 `--yes`，否则拒绝执行。按 id 删除不需要确认。

**退出码。** `0` 成功；`1` 出错（错误信息以 `error:` 开头）；`2` 是 `session purge` 删除后仍发现有文件提到该会话 id（会逐条列出），或有文件没删掉、读不出来因而无法确认；`130` 被 Ctrl-C 中断。命令为清理而退出的桌面应用（`--force`、`--restart-app`），事后重新打开失败时只给出 `warning: cannot open <App>; open it manually`，不改变退出码，也不掩盖清理本身的错误。

## session：本机会话管理

Claude Code 和 Codex 的会话默认存放在 `~/.claude` 和 `~/.codex`，可分别用 `CLAUDE_CONFIG_DIR` 和 `CODEX_HOME` 覆盖。Antigravity 的三个会话目录为 `~/.gemini/{antigravity,antigravity-cli,antigravity-ide}`，用 `--agent antigravity` 可一起查看。

### session list

默认按项目分组列出会话（可用 `--group-by agent` 按客户端分组，`--sort size` 按体积降序排序）。每条会话首行用各客户端品牌主题色（支持 TrueColor 自动启用与 256 色回退）按各家真实产品名标出对应端，并与可见端联动（Desktop / Cloud 会话加粗突出，CLI 会话去粗体柔和展示）：
- Claude 珊瑚陶土橙 `#E5633A`：`[claude]`（Desktop 可见）/ `[claude-code]`（仅 CLI 或 `desktop-deleted`）
- Codex 深靛紫 `#5B35D5`：`[chatgpt]`（Desktop / Cloud 可见）/ `[codex]`（仅 CLI）
- Antigravity 天穹蓝 `#1A88E8`：`[antigravity]`（Desktop）/ `[antigravity-ide]`（IDE）/ `[antigravity-cli]`（CLI）

次行左侧只保留会话 ID（不再重复写 `Desktop` / `CLI`），右侧与首行体积右对齐展示增量状态与计数（`N subagents`、`N snapshots`、`Cloud`、`desktop-deleted`、`[archived]`）；未关联项目的会话归在 `No Project`，Claude / Codex 临时目录分别归并到 `Claude Scratch` / `Codex Scratch`；Codex 独有的 `profile` / `provider` 在有值时单独成行展示，避免横向截断。默认折叠主会话派生的 subagent 与 Claude Desktop rewind 历史快照；`--include-subagents` 树状展开 subagent，`--verbose` 显示 profile 来源、历史快照 ID 和首尾预览，`--json` 输出结构化数组（含 `product`、`visibility_label`、`surface`、`is_subagent`、`parent_id`、`subagent_count`、`subagent_ids`、`prior_session_count`、`prior_session_ids`）。

页脚提供两列对齐的「**快捷命令**」面板，按当前筛选结果动态预测可直接复制执行的常用命令：
- 始终置顶真实诊断告警（Claude `desktop-deleted` 幽灵会话、无主衍生物、未定义 Codex `model_provider`）；
- 全量或单端浏览时提供聚焦最大项目、按客户端/项目分组、主客户端筛选、仅看 CLI 会话、展开子会话、关键词搜索，以及安全的按 ID 预览删除（`session purge --dry-run <ID>`），绝不盲目推荐按 Agent 全量删除；
- 浏览 Codex 会话时自动给出从当前 `profile` / `provider` 迁移的 `session set-provider` 命令；
- 筛选收窄到项目/关键词/时间段时给出匹配的 `session purge --agent ... --dry-run` 预览命令；仅命中 1 条会话时直接填入无冲突短前缀给出 `show` / `resume` / `purge --dry-run`；空结果时给出逐步放宽筛选的命令。

```sh
devflow-cli session list --since 7d
devflow-cli session list --group-by agent --sort size
devflow-cli session list --older-than 30d
devflow-cli session list -q Meego
devflow-cli session list --include-subagents
devflow-cli session list --project devflow --json
```

### session show

查看单条会话的完整画像：客户端与来源端、可见性、更新时间、体积、所属项目与存储路径、Codex profile/provider 定义检查、subagent 子树、rewind 历史快照、首尾消息预览以及可直接复制的恢复/预览删除命令。支持唯一短 ID 前缀与 `--json`。

```sh
devflow-cli session show 829f193c
devflow-cli session show 01a2ca90 --json
```

### session resume

根据会话 ID 或唯一短前缀定位所属客户端，自动切换到原工作目录并拉起对应 CLI（`claude --resume <id>`、`codex [--profile <p>] resume <id>`、`agy --resume <id>`）。加 `--dry-run` 只打印将执行的命令，不启动客户端；配合 `--dry-run --json` 输出结构化 JSON。

```sh
devflow-cli session resume 01a2ca90
devflow-cli session resume 829f193c --dry-run
devflow-cli session resume 829f193c --dry-run --json
```

### session purge

彻底删除会话：转录文件、SQLite 记录、桌面应用缓存和日志里的残留一起清掉。三种选目标的方式：

- 给会话 id（UUID 或 `codex://threads/<uuid>` 链接），可以混合不同 Agent；
- `--agent` 加筛选条件，删除这个 Agent 匹配的未归档会话（可以用 `--keep` 保留个别主会话及其关联 subagent）；再加 `--all` 会包含归档会话。同一个 id 有几份转录、只有一部分符合条件时，会保留并提示；
- `--desktop-deleted`，删除在 Claude Desktop 里删过、但 CLI 还能 resume 的 Claude Code 会话。同一个 id 还有别的转录没在 Claude Desktop 里删过时，会保留并提示。

三个客户端的主会话派生的 subagent 都会随主会话一起删除，Claude Desktop 对话的 rewind 历史快照也会随当前会话一起清理；`--dry-run` 会树状列出来，批量确认也会提示关联的 subagent 与历史快照数量。如需只删单个 Codex 或 Antigravity subagent（或单份历史快照），可直接传它的会话 id；使用 `--keep` 保留主会话时会同时保护它名下的 subagent 与历史快照。Codex 通过选中文本等开启的分支对话（attached thread）和 Antigravity 的克隆/分叉会话视作独立会话保留，不随原会话级联删除。

ChatGPT 正在运行时拒绝删除 Codex 会话，Antigravity / Antigravity IDE 正在运行时拒绝删除 Antigravity 会话，加 `--force` 会先退出对应应用、删除后再打开。有进程占用目标文件时，`--terminate-holders` 会结束这些进程（不会结束 CLI 自己及其父进程）。Linux 上无权查看的进程（其他用户的或受系统保护的）会跳过并给出警告；其中若有当前用户的 Agent 客户端进程，则拒绝删除。

删除只针对目标会话自己的内容，别的会话提到它的 id 时保留原文，并在最后列出来。有两类内容分不开，会整行或整个文件删掉：日志里提到该 id 的行；Antigravity 应用的浏览器缓存里含有该 id 的文件（可能同时缓存了别的会话的内容，应用需要时会重新生成）。

```sh
devflow-cli session purge --agent codex --older-than 30d --dry-run    # 先看会删哪些
devflow-cli session purge --desktop-deleted --dry-run --json          # JSON 格式预览
devflow-cli session purge 01a01234 5e2b1234                           # 支持唯一短前缀
devflow-cli session purge --all --agent claude --keep <ID>
devflow-cli session purge --agent claude --project api --project web --dry-run   # 一次覆盖多个项目
```

### session gc

回收 `purge` 够不到的残留，分两类：所属会话已经不存在的衍生文件和记录（默认回收），以及按时间判断的缓存和日志（只有加 `--older-than` 才回收）。不会碰仍存在的会话、转录、审计记录和任何真相源。被其他进程占用的条目会跳过并给出警告。

ChatGPT 正在运行时会跳过 Codex 数据库和桌面状态文件（`.codex-global-state.json` / `.sqlite`）的清理（会先只读估算一遍，确实有可清的内容才告警），Antigravity / Antigravity IDE 正在运行时会跳过它们占用的缓存。加 `--force` 会先退出确实挡住了清理的应用，回收完成后（出错也一样）重新打开；没挡住清理的应用不动。退出失败时报错并以退出码 1 结束，不做清理。`--force --dry-run` 不退出任何应用，只说明实际执行时会退出并重新打开哪些应用。Claude Desktop 运行时跳过的条目不受 `--force` 影响。

判断不出会话是否还在时，相关清理会跳过并给出 `warning:`。常见原因：

- 找不到或读不出会话数据库，或者有会话目录读不了；
- 运行中的 Claude Code 会话登记不完整；
- 某个 Codex 会话查不出工作目录，或读不出桌面状态文件（影响 `~/Documents/Codex` 下的无项目工作目录）；
- 任何一个 ChatGPT 会话列表还没完成同步（影响 `visualizations/`、无项目工作目录及其状态引用）；
- 某个 Antigravity 数据目录里没有 `conversations`；
- `CLAUDE_CONFIG_DIR` 不是 `~/.claude`（影响各配置目录共用的 Claude Desktop 面板和临时目录）。

确认没有 ChatGPT 云端列表时（没有目录库，或在可识别的目录库 schema 中确认没有 ChatGPT 主机），本地无主记录和无项目工作目录照常清理。列表没同步完、读不出来或无法确认时，依赖云端对话 id 的清理会跳过，登记过的产出目录会保留。

删除每一项之前会重新确认它仍然没有主人，按时间回收的会重新确认仍然过期。符号链接指向存储目录之外的内容不会删除。

```sh
devflow-cli session gc --dry-run
devflow-cli session gc --dry-run --json
devflow-cli session gc --agent codex --older-than 30d
devflow-cli session gc --force   # ChatGPT 在运行：退出 → 回收 → 重新打开
```

### session set-provider

改写 Codex 会话保存的模型服务商，用于 ChatGPT Desktop 报"找不到 provider"的情况。会同时改 Codex 会话库、桌面目录和 rollout 文件头，并同步更新该会话派生的 subagent；中途失败时撤回已写入的改动，别的程序在此期间改过的值保留。目标服务商（`--provider`，默认 `openai`）必须在当前 Codex 配置里定义过；它定义在某个 profile 配置文件里时，用 `--provider-profile` 指明。可以给会话 id，也可以用 `--from-provider`（按当前保存的服务商）、`--profile` 等筛选条件选出会话，两者不能同时用。不写 `--provider-profile` 时，CLI 先在主 `config.toml` 里找目标服务商，找不到再用唯一定义了它的 profile；只在 profile 里定义的服务商，ChatGPT Desktop 和普通 `codex resume` 打不开改过的会话，要用 `codex --profile <name> resume <id>`。ChatGPT 必须先退出，或加 `--force` 自动退出再打开。

```sh
devflow-cli session set-provider 01a01234-...
devflow-cli session set-provider --from-provider openai --provider custom   # openai 的会话改成 custom
devflow-cli session set-provider --profile custom --provider openai         # 改回 openai
```

### session refresh

只清缓存，不碰真相源。`--app chatgpt` 清掉 ChatGPT Desktop 的会话列表缓存，让它从云端重新拉取，会话内容保留。`--app claude-desktop` 去掉 Claude Desktop 面板里 CLI 转录已不存在的条目，并列出在 Claude Desktop 里删过、CLI 仍能 resume 的会话，提示用 `session purge --desktop-deleted` 删除。`--app antigravity` 刷新 Antigravity 的本地会话列表。`--restart-app` 会先退出应用、刷新后重新打开，只支持 macOS。

```sh
devflow-cli session refresh --app chatgpt --restart-app
devflow-cli session refresh --app claude-desktop
devflow-cli session refresh --app antigravity
```

## plugin：插件安装与更新

插件命令从 CLI 所在的仓库读取插件（用 `install.sh` 安装时为 `~/.devflow/source`）。Claude Code 和 Codex 将仓库登记为市场，市场名 `evolvereix` 和插件 ID `devflow@evolvereix` 来自 `.claude-plugin/marketplace.json`。Antigravity 用 `agy` 直接从插件目录安装 `devflow`。单文件版 CLI 不含插件，运行插件命令需要源码仓库。

### plugin install

默认向检测到的客户端安装插件，重复运行会跳过已从同一来源安装的插件。Claude Code 和 Codex 遇到已指向其他来源的 `evolvereix` 时会提示移除命令。

只装 Antigravity 可运行 `devflow-cli plugin install --agent antigravity`。手动安装时，在仓库根目录运行 `agy plugin install ./plugins/devflow`。插件复制到 `~/.gemini/config/plugins/devflow`，供 Antigravity 2.0、Antigravity IDE 和 `agy` 共用。如果同名插件从其他来源导入（例如 `claude-code`），先用 `agy plugin uninstall devflow` 卸载，再安装原生插件。

### plugin status

显示各客户端的检测结果、插件安装状态、已装版本和仓库版本；加 `--json` 输出结构化 JSON。Claude Code 和 Codex 还显示市场登记及来源，来源与当前仓库不符时会提示。Antigravity 若检测到导入的同名插件，会提示其来源。

### plugin update

把已装插件更新到仓库里的版本。Claude Code 执行 `marketplace update` 和 `plugin update`。Codex 对本地目录市场重新执行 `plugin add`，对 Git 市场先 `marketplace upgrade` 再 `plugin add`。Antigravity 重新执行 `agy plugin install <插件目录>`，原地替换插件并保留启用状态。如果插件从其他来源导入，只有 Antigravity 会因来源冲突而更新失败；要改用原生插件，先运行 `agy plugin uninstall devflow`，再运行 `devflow-cli plugin install`。

### plugin uninstall

Claude Code 和 Codex 卸载插件后，移除来源是当前仓库的市场登记；同名市场来自其他来源时保留，并给出手动移除的命令。Claude Code 只处理装在 user scope（用户级）的插件；插件还装在 project 或 local scope 时，市场登记也会保留。Antigravity 执行 `agy plugin uninstall devflow`。已卸载的插件会跳过。

```sh
devflow-cli plugin install --agent codex
devflow-cli plugin status
devflow-cli plugin update
```

## update：更新 CLI

在 CLI 所在的 git 仓库里拉取 `origin` 并快进，随后默认执行一次 `plugin update`。

| 参数 | 作用 |
| --- | --- |
| `--check` | 只报告 CLI 和插件有没有新版本，不改代码和已装插件；会联网 `git fetch`，更新仓库里的远端分支记录（可配合 `--json`） |
| `--dry-run` | 只打印将执行的步骤，包括插件更新命令 |
| `--cli-only` | 只更新 CLI，不更新插件 |
| `--ref REF` | 更新到指定分支或 tag；默认是当前上游分支，没有上游时用 `origin` 的默认分支 |
| `--force` | 丢弃本地改动，强制对齐远端 |
| `--json` | 配合 `--check` 输出结构化 JSON |

工作区有未提交的改动时会拒绝更新。更新后会用新代码运行一次 `--version` 自检，失败时给出回滚命令。单文件版不能自更新，需要重新打包。

## doctor

一站式只读健康体检：展示运行环境（CLI 版本、Python 版本、系统与安装模式），聚合检查 Claude Code / Codex / Antigravity 的插件状态与来源冲突（识别开发 clone 场景）、个人 skill 同步与冲突、全局指令文件（`CLAUDE.md` / `AGENTS.md` / `GEMINI.md`）关键引导一致性、以及会话磁盘占用、分客户端无主衍生物、`desktop-deleted` 残留和未定义的 Codex provider，最后输出可直接复制的「快捷命令」。加 `--strict` 可在存在告警（`healthy=false`）时返回退出码 1，适合脚本或 CI 门禁。

```sh
devflow-cli doctor
devflow-cli doctor --json
devflow-cli doctor --strict
```

## skill：查看与同步跨客户端个人技能

`skill list` 和 `skill sync` 面向所有终端用户，查看与管理个人技能目录。仓库维护命令已收拢到 `repo` 域（同时保留 `skill validate/new/pack` 兼容）。

### skill list

扫描 `~/.agents/skills`、`~/.claude/skills` 与 `~/.gemini/config/skills`，以矩阵形式展示每个个人 skill 在 Claude / Codex / Antigravity 三端的可见性、同步状态、同名冲突与失效软链，并提示待同步项。支持 `--json`。

```sh
devflow-cli skill list
devflow-cli skill list --json
```

### skill sync

Codex 和 Antigravity 直接读取 `~/.agents/skills`。`devflow-cli skill sync` 扫描该目录的直接子项，并在 `~/.claude/skills` 下为每个符合条件的技能建立同名符号链接。源目录中的条目名称不能以 `.` 开头，且必须是含有 `SKILL.md` 文件的目录，指向这类目录的符号链接也算。

同步会检查直接指向源目录子项的链接，移除其中已失效或名称不匹配的链接。目标位置已有同名文件、目录或指向其他位置的链接时，同步会跳过该项。用 `AGENTS_SKILLS_DIR` 指定其他源目录，用 `CLAUDE_CONFIG_DIR` 指定其他 Claude Code 配置目录，链接建在其 `skills/` 子目录中。支持 `--dry-run` 与 `--json`。

```sh
devflow-cli skill sync --dry-run          # 预览链接变更，不写入
devflow-cli skill sync --dry-run --json   # JSON 格式预览
devflow-cli skill sync                    # 应用变更
```

## repo 与仓库维护

在 devflow 源码仓库根目录使用 `devflow-cli repo <validate|new|pack>`（兼容旧写法 `devflow-cli skill <validate|new|pack>`）。

### skill validate

检查 `plugins/*/skills/` 下的 `SKILL.md` 文件头、技能名与目录名、相对引用、疑似私密内容（本机路径、密钥）以及 Codex 的 `agents/openai.yaml`。两端触发策略必须一致，布尔值只接受不带引号的 `true` 或 `false`。设置 `disable-model-invocation: true` 时，必须提供 `agents/openai.yaml` 并在 `policy` 下设置 `allow_implicit_invocation: false`。两端均默认允许自动触发。

提交技能前运行 `./bin/devflow-cli skill validate --all`。加上 `--all` 会核对每个插件的 Claude Code、Codex 和 Antigravity 三份清单，确保 `name`、`version` 和 `description` 相同、版本号与 `lib/_version.py` 一致，同时检查 Antigravity 清单的字段、作者、默认启用状态、图标路径和推荐提示语。

### skill new

用 `templates/` 下的模板（`generic` 或 `review`）新建 `plugins/<plugin>/skills/<skill-id>/`。skill id 必须是 kebab-case。同一个插件里加 skill 不用改 `marketplace.json`，但要升插件版本号。新建前先读 [Skill 设计规范](skill-design.md)。

### skill pack

把 skill 目录打成 `.tar.gz` 和 `.zip`，放到 `dist/skills/`，文件名带插件版本号，用于把单个 skill 交给不装插件的人。压缩包含 skill 目录和仓库的 `LICENSE`。在 Git 仓库里只收已跟踪的文件，隐藏文件一律不收，未跟踪的文件会逐个提示。引用了目录外文件或未收入文件的 skill 会被拒绝，新文件要先 `git add`。目录内指向文件的相对符号链接按目标内容存放。

```sh
./bin/devflow-cli skill validate --all
./bin/devflow-cli skill new --template review my-review
./bin/devflow-cli skill pack polish
```

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `DEVFLOW_HOME` | 安装根目录，默认 `~/.devflow`（`install.sh` 与 `update` 共用） |
| `DEVFLOW_REPO_URL`、`DEVFLOW_REF` | `install.sh` 的仓库地址和分支，等同 `--repo`、`--ref` |
| `DEVFLOW_NO_PLUGIN` | 设为 `0` 以外的非空值（如 `1`）时 `install.sh` 只装 CLI，等同 `--no-plugin` |
| `DEVFLOW_PROFILE` | `install.sh` 写入 PATH 的 shell 配置文件，默认按当前 shell 推断 |
| `DEVFLOW_PLUGIN_TIMEOUT` | 调用 `claude` / `codex` / `agy` 插件子命令的超时秒数，必须为正数，默认 `30` |
| `AGENTS_SKILLS_DIR` | `skill sync` 的源目录，默认 `~/.agents/skills` |
| `ANTIGRAVITY_GEMINI_DIR` | Antigravity 会话的基准目录，默认 `~/.gemini`。显式指定时只扫描该目录下的三个标准会话目录。 |
| `ANTIGRAVITY_APP_DATA_DIR` | 使用默认基准目录时，额外扫描该路径。若它与标准目录重合，则只扫描一次。 |
| `CLAUDE_CONFIG_DIR`、`CODEX_HOME` | 分别指定 Claude Code 和 Codex 的会话配置目录。`skill sync` 将链接建在 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills` |
| `NO_COLOR` | 设为非空时关闭彩色输出（优先级高于 `CLICOLOR_FORCE` / `FORCE_COLOR`；也可在命令行加 `--no-color`） |
| `CLICOLOR_FORCE`、`FORCE_COLOR` | 非空且不为 `0` 时在管道中强制启用彩色输出（例如配合 `less -R`） |
