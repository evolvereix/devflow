---
name: browser-routing
description: Load before using the user's signed-in default browser session or an existing tab, attaching remote debugging such as chrome-devtools-mcp to the user's browser, working around a native browser tool failure, or delegating a browser task with these needs. Not needed for public or local pages the host handles natively.
---

# Browser routing

Follow the host's native browser guidance. Check which tools this session offers.

Use the user's default browser for pages that require the user's signed-in identity. The default browser is the system default unless the user's instructions name another one. On macOS, the `https` handler in `~/Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist` identifies the system default. If you cannot determine it, ask. If that browser is unavailable, cannot be identified or is not signed in, report the blocker. Never switch to another browser without the user's consent. When delegating, include this identity requirement in the brief.

Permission denials and intentionally masked content are not tool failures. Never switch tools to bypass them.

## Personal environment

The Dia notes in this skill apply only when Dia is the default browser. On macOS, Dia stores its profiles under `$HOME/Library/Application Support/Dia/User Data`. Browsers do not share sign-ins. Confirm the target browser and any existing tab the user asked you to use.

## Host-specific notes

Checked 2026-12-16 against the Codex `chrome` plugin and Antigravity on macOS.

- **Claude Code.** `list_connected_browsers` lists all browsers connected to the account, including those on other computers. `onThisComputer` and `isLocal` only hint at the device. Neither proves it's the default browser. Ask the user if unsure. Checked 2026-12-14 against Claude Code.
- **Codex.** Report connection problems and recommend official diagnostics and reinstallation first. Never create or modify native messaging manifests. If the target browser is Dia, note that OpenAI's support list and diagnostics omit it, and share the [Dia native messaging notes](references/dia-native-messaging.md) if needed.
- **Antigravity.** Neither browser backend (built-in browser or Chrome DevTools) automatically accesses Dia, so check the tools in the current session.

## Known issues

Observed 2026-11-07 with Claude in Chrome 1.0.105 and Dia 1.56.0.

- `read_page`, `find` and `get_page_text` miss cross-origin iframe content. `read_page` also misses shadow DOM and same-origin frame structure. If a screenshot shows content but text is empty or only the root appears, check `document.querySelectorAll('iframe')`. For a tool limitation, use screenshot coordinates to click or type.
- Network recording starts at the first `read_network_requests` call. Call it before triggering requests. Inner-frame console logs may be missing.
- `resize_window` can report success without resizing. Verify `innerWidth`.
- `form_input` on selects and checkboxes produces `isTrusted:false`. Click instead if the page checks it.
- `[BLOCKED: ...]` in JavaScript output marks redaction. Exclude it from page content.

## Default-browser safety

If an extension disconnects, follow the host's diagnostics. Do not repair configuration yourself. `chrome-devtools-mcp` can access every tab, cookies and saved data. Use it only if the extension is unavailable or lacks a required capability, and only with a Chromium-based browser. If the default browser is not one (Safari, Firefox), report the blocker. If its tools are missing, tell the user. Never write a temporary client for the default browser.

- **Audits.** Lighthouse navigation clears site storage and caches by default in `chrome-devtools-mcp` 1.16.0. Performance traces may send URLs to CrUX. Use a separate test browser or user data directory. Do not run these on the default browser unless necessary and the user approves after you explain the impact.
- **Connection.** Never attach multiple agents via `chrome-devtools-mcp` to the same default browser instance concurrently. Ask the user to enable remote debugging if needed. Never enable remote debugging yourself.
- **Ownership.** With `chrome-devtools-mcp`, only operate on or close pages you can prove you created. If you cannot prove ownership, stop and tell the user.

Before connecting, read the [chrome-devtools-mcp connection and page ownership guide](references/chrome-devtools-mcp.md).

## Diagnostics

Run `scripts/probe.sh [project-dir]` only for Dia connection or tool availability problems. It checks static prerequisites without modifying user configuration, browser profiles or business data. Version checks may write temporary cache files.

- **Claude.** The probe checks only `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`) for user and exact project settings, plus `<project-dir>/.mcp.json` (default project `$PWD`). `ABSENT` applies only to these files. The probe excludes plugin-provided and managed MCP servers.
- **Codex.** The probe runs `codex mcp list --json` in the target project directory. On failure, it uses Python’s `tomllib` to read only `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`).
- **Antigravity.** The probe checks `~/.gemini/config/mcp_config.json`.

`UNKNOWN` means the probe could not determine registration (for example, no `codex` and Python older than 3.11) and does not imply the server is unregistered.

Installation, connectivity, Dia identity and tool availability in this session are separate facts. Verify connectivity with an actual call in the host.
