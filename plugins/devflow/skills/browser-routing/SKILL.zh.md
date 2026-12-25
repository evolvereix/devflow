# 浏览器路由（中文对照版）

遵循宿主的原生浏览器指引。先检查当前会话实际提供的工具。

需要用户登录身份的页面，使用用户的默认浏览器，即系统默认浏览器；用户指令另有指定时，以指定的为准。macOS 上可从 `~/Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist` 的 `https` 处理程序查到系统默认浏览器。查不到时询问用户。若该浏览器不可用、无法确认或没有登录，报告卡点，未经用户同意不得切换到其他浏览器。委派时在任务说明中写明这一身份要求。

权限拒绝和内容被刻意遮蔽都不属于工具故障。严禁切换工具绕过这些限制。

## 个人环境

本技能中关于 Dia 的说明仅在默认浏览器是 Dia 时适用。macOS 上的 Dia 将个人资料存放在 `$HOME/Library/Application Support/Dia/User Data`。各浏览器的登录态互不共享。确认目标浏览器，并核实用户指定的已有标签页。

## 宿主特有注意事项

2026-12-16 在 macOS 上核验了 Codex 的 `chrome` 插件和 Antigravity 的宿主能力。

- **Claude Code** 的 `list_connected_browsers` 列出该账号连接的所有浏览器，可能包括其他电脑上的浏览器。`onThisComputer` 和 `isLocal` 只能辅助判断设备，无法证明目标是默认浏览器。不确定时询问用户。2026-12-14 核验于 Claude Code。
- **Codex** 出现连接问题时如实报告，先引导用户按官方流程诊断和重装。代理绝不创建或修改原生消息清单。目标浏览器是 Dia 时，说明官方支持列表和诊断流程均不含 Dia，必要时提供 [Dia 原生消息说明](references/dia-native-messaging.md)。
- **Antigravity** 的两种浏览器后端（内置浏览器或 Chrome DevTools）都不会自动访问 Dia，以当前会话的工具为准。

## 已知缺陷

以下缺陷实测于 2026-11-07，使用 Claude in Chrome 1.0.105 和 Dia 1.56.0。

- `read_page`、`find` 和 `get_page_text` 读不到跨域 iframe 的内容。`read_page` 还会遗漏 shadow DOM 和同源框架结构。如果截图里有内容，但读不到文字或几乎只返回根节点，用 `document.querySelectorAll('iframe')` 检查是否存在内嵌框架。确认是工具局限后，可按截图坐标点击或输入。
- 网络记录从首次调用 `read_network_requests` 才开始，触发请求前先调用一次。内层框架的控制台日志可能缺失。
- `resize_window` 可能报告成功但视口没变，请核对 `innerWidth`。
- `form_input` 操作下拉框和复选框会产生 `isTrusted:false`。如果页面检查该值，请改用点击。
- JavaScript 输出中的 `[BLOCKED: ...]` 是脱敏标记，不计入页面内容。

## 默认浏览器安全

扩展失联时，遵循宿主的诊断流程，不自行修复配置。`chrome-devtools-mcp` 能访问所有标签页、Cookie 和已保存的数据，仅在扩展不可用或缺少必要能力时使用，且只适用于 Chromium 内核的浏览器。默认浏览器不是这类浏览器（如 Safari、Firefox）时，报告卡点。如果这组工具不可用，告知用户。不得编写临时客户端连接默认浏览器。

- **审计。** 默认配置下，`chrome-devtools-mcp` 1.16.0 的 Lighthouse 导航模式会清理站点存储和缓存。性能追踪可能把网址发送给 CrUX。默认使用独立测试浏览器或独立用户数据目录。确需在默认浏览器上运行时，先说明影响并征得用户同意。
- **连接。** 禁止多个代理同时通过 `chrome-devtools-mcp` 连接同一默认浏览器实例。如需开启远程调试，请用户操作。绝不自行开启远程调试。
- **页面归属。** 使用 `chrome-devtools-mcp` 时，只能操作或关闭能证明由自己创建的页面。无法证明归属时，停止并告知用户。

连接前请阅读 [chrome-devtools-mcp 连接配置与页面归属流程](references/chrome-devtools-mcp.md)。

## 诊断

仅当 Dia 连接或工具可用性出问题时才运行 `scripts/probe.sh [project-dir]`。脚本检查静态前提，不修改用户配置、浏览器资料和业务数据。版本命令可能写入临时缓存。

- **Claude** 只检查 `~/.claude.json`（或 `$CLAUDE_CONFIG_DIR/.claude.json`）中的用户级和精确匹配的项目配置，以及 `<project-dir>/.mcp.json`（项目目录默认为 `$PWD`）。`ABSENT` 仅表示这些文件中未找到注册项，检查范围不含插件或托管的 MCP 服务。
- **Codex** 在目标项目目录中运行 `codex mcp list --json`。失败时用 Python 的 `tomllib` 仅读取 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）。
- **Antigravity** 检查 `~/.gemini/config/mcp_config.json`。

`UNKNOWN` 表示无法确定（例如没有 `codex` 且 Python 版本低于 3.11），不等于未注册。

已安装 ≠ 已连接 ≠ 连的是 Dia ≠ 当前会话有这个工具。实际连通性以宿主内的真实调用为准。
