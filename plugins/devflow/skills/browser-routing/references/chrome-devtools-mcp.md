# Using chrome-devtools-mcp with the default browser

## Connection

These steps work only with Chromium-based browsers. For any other default browser, such as Safari or Firefox, stop and report the blocker.

If needed, ask the user to tick “Allow remote debugging for this browser instance” at `chrome://inspect/#remote-debugging`. Never enable remote debugging yourself. No restart is needed. Check for `DevToolsActivePort` in the user data directory. For Dia use `--autoConnect --userDataDir "$HOME/Library/Application Support/Dia/User Data"`. Omit `isolatedContext` when sign-in is needed.

If the connection times out, ask the user to check for a prompt and retry only once.

On the user's browser, run the smallest test case once. Ask before repeating it or adding cases. After 2–3 failures of the same action, stop and report what you tried.

## Page ownership

Based on the [upstream `chrome-devtools-mcp` tool reference](https://github.com/ChromeDevTools/chrome-devtools-mcp/blob/main/docs/tool-reference.md). Unverified in practice as of 2026-12-14.

1. If a page tool lacks a `pageId` parameter (older version or disabled page-id routing), stop and tell the user. Never fall back to global `select_page`.
2. Generate a one-time marker (`devflow-` plus at least 8 random hex digits). Use `new_page` to open `about:blank#<marker>`. Prefer `background: true` when supported to avoid stealing focus. Never append the marker to the target URL.
3. If `new_page` rejects the URL or `list_pages` does not show exactly one page with that exact URL including the marker, stop and tell the user. Never infer ownership from list differences.
4. Record the matching `pageId`. Explicitly bind every action to this `pageId`, starting with navigation to the target URL. Never pick by `[selected]`. Never print URLs or content of tabs you didn't open.
5. After reconnects, timeouts or unexpected navigation, check `list_pages`. If the `pageId` is missing or you cannot confirm it's still the same page, stop and tell the user. Never reuse an old ID to guess a match.
6. **Finish.** Close only the `pageId` you confirmed with the marker at creation and kept bound since. If that binding was lost (for example after a reconnect), leave the page open and tell the user. Remind the user to restore only remote debugging settings changed for this task.
