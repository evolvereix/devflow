# Dia native messaging on macOS

**For users only.** Agents must never create or modify native messaging manifests.

## What Dia launched

Observed 2026-12-14 with Dia 1.61.0.

`ps` showed Dia as the parent of both Codex’s `ChatGPT for Chrome` and Claude in Chrome’s `/Applications/Claude.app/Contents/Helpers/chrome-native-host`. The directory `~/Library/Application Support/Dia/User Data/NativeMessagingHosts/` was empty. Both manifests were present in Chrome’s directory.

**Inference.** These observations and strings in the Dia binary suggest that Dia reuses Chrome’s `NativeMessagingHosts` directory. On the machine observed, an empty Dia directory did not require manual registration. Other setups may differ.

## If Dia won't connect

Follow official diagnostics and reinstall guidance first. If the problem persists, check these in order.

1. Is a Dia window open?
2. Is the extension enabled in the current Dia profile?
3. Does `~/Library/Application Support/Google/Chrome/NativeMessagingHosts/` contain `com.openai.codexextension.json` (Codex) or `com.anthropic.claude_browser_extension.json` (Claude)?

Use `scripts/probe.sh` to check for the manifests. It cannot verify a live connection.
