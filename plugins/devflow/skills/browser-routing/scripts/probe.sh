#!/usr/bin/env bash
# Usage: scripts/probe.sh [project-dir] (defaults to $PWD).
# Do not modify user configuration, browser profiles or business data. Version checks may write temporary caches.
set -u
exec 2>/dev/null  # Keep diagnostics and child-process stderr out of the report.
# Never print private paths, URLs, cookies, profile contents or accounts.

if [[ $(uname -s) != Darwin ]]; then
    printf '%s\n' 'This probe supports macOS only.'
    exit 0
fi

project=${1-"$PWD"}
if [[ $# -gt 1 || -z $project ]]; then
    printf '%s\n' 'Usage: scripts/probe.sh [project-dir]'
    exit 2
fi
[[ $project == /* ]] || project="$PWD/$project"
claude_label='~/.claude.json'
if [[ -n ${CLAUDE_CONFIG_DIR:-} ]]; then
    claude_label='$CLAUDE_CONFIG_DIR/.claude.json'
fi
project_scope=current
if [[ $# -eq 1 ]]; then project_scope=specified; fi
claude_label+=" (user + exact $project_scope project) + .mcp.json"
antigravity_label='~/.gemini/config/mcp_config.json'

probe_version() {
    local label=$1 output pattern='^([a-zA-Z-]+[[:space:]]+)?v?([0-9]+(\.[0-9]+)+)'
    shift
    if output=$("$@") && [[ $output =~ $pattern ]]; then
        printf 'PRESENT %s %s\n' "$label" "${BASH_REMATCH[2]}"
    else
        printf 'UNKNOWN %s version\n' "$label"
    fi
}

probe_version claude claude --version
probe_version codex codex --version
for app in Antigravity Dia 'Google Chrome'; do
    bundle="/Applications/$app.app"
    if [[ -d $bundle ]]; then
        printf 'PRESENT %s.app\n' "$app"
        probe_version "$app" defaults read "$bundle/Contents/Info.plist" CFBundleShortVersionString
    elif [[ -x /Applications ]]; then
        printf 'ABSENT %s.app\n' "$app"
    else
        printf 'UNKNOWN %s.app\n' "$app"
    fi
done

dia="${HOME:-}/Library/Application Support/Dia/User Data"
chrome_native="${HOME:-}/Library/Application Support/Google/Chrome/NativeMessagingHosts"

# A missing path is conclusive only if its nearest existing parent is accessible.
path_status() {
    local path=$1
    if [[ ${HOME:-} != /* ]]; then
        printf UNKNOWN
    elif [[ -e $path ]]; then
        printf PRESENT
    else
        while [[ $path != / && ! -e $path ]]; do
            path=${path%/*}
            path=${path:-/}
        done
        if [[ -x $path ]]; then printf ABSENT; else printf UNKNOWN; fi
    fi
}

for item in com.openai.codexextension.json com.anthropic.claude_browser_extension.json; do
    printf '%s Chrome NativeMessagingHosts/%s\n' \
        "$(path_status "$chrome_native/$item")" "$item"
    printf '%s Dia NativeMessagingHosts/%s\n' \
        "$(path_status "$dia/NativeMessagingHosts/$item")" "$item"
done

printf '%s Dia DevToolsActivePort\n' "$(path_status "$dia/DevToolsActivePort")"

shopt -s nullglob
probe_extension() {
    local label=$1 id=$2 profile status=ABSENT
    if [[ $(path_status "$dia") == ABSENT ]]; then
        status=ABSENT
    elif [[ ${HOME:-} != /* || ! -r $dia || ! -x $dia ]]; then
        status=UNKNOWN
    else
        for profile in "$dia"/*/; do
            case $(path_status "${profile}Extensions/$id") in
                PRESENT) status=PRESENT; break ;;
                UNKNOWN) status=UNKNOWN ;;
            esac
        done
    fi
    printf '%s Dia %s extension\n' "$status" "$label"
}
probe_extension ChatGPT hehggadaopoacecdllhhajmbjkdcmajg
probe_extension Claude fcoeoabgfenejglbffodgkkbkcdhcgfn

# Keep raw configuration and parse errors out of shell output. Isolate each read.
if ! python3 -I -B -S - "$project" "$claude_label" "$antigravity_label" <<'PY'
import json
import os
from pathlib import Path
import re
import subprocess
import sys

project_dir, claude_label, antigravity_label = sys.argv[1:]
home = Path(os.environ["HOME"])
if not home.is_absolute():
    sys.exit(1)

def read_json(path):
    data = path.read_text(encoding="utf-8")
    return json.loads(data) if data.strip() else {}

def presence(found):
    return "PRESENT" if found else "ABSENT"

def matches(value):
    return isinstance(value, str) and re.search(r"(?:^|[\s/=])chrome-devtools-mcp(?:$|[@/\s])", value)

def is_devtools(name, server):
    args = server.get("args")
    return (name == "chrome-devtools-mcp" or matches(server.get("command"))
            or isinstance(args, list) and any(map(matches, args)))

def registered(servers):
    return isinstance(servers, dict) and any(
        is_devtools(name, server) for name, server in servers.items() if isinstance(server, dict)
    )

def claude_user_registered():
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home)
    config = read_json(config_dir / ".claude.json")
    if registered(config.get("mcpServers")):
        return True
    wanted = {os.path.normpath(project_dir), os.path.realpath(project_dir)}
    for key, project in config.get("projects", {}).items():
        if not isinstance(project, dict) or not registered(project.get("mcpServers")):
            continue
        if os.path.normpath(key) in wanted or os.path.realpath(key) in wanted:
            return True
    return False

def claude_project_registered():
    return registered(read_json(Path(project_dir) / ".mcp.json").get("mcpServers"))

def probe_codex():
    try:
        output = subprocess.check_output(["codex", "mcp", "list", "--json"], cwd=project_dir, timeout=10)
        servers = json.loads(output)
        if not isinstance(servers, list):
            raise ValueError()
        found = any(is_devtools(s["name"], s["transport"]) for s in servers)
    except FileNotFoundError as error:
        cli_reason = "codex CLI failed" if error.filename == project_dir else "codex CLI not found"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        cli_reason = "codex CLI failed"
    else:
        print(presence(found), "Codex CLI chrome-devtools-mcp")
        return

    try:
        import tomllib
    except ImportError:
        print(f"UNKNOWN Codex chrome-devtools-mcp ({cli_reason}; Python 3.11+ unavailable)")
        return
    config = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
    try:
        with config.open("rb") as file:
            status = presence(registered(tomllib.load(file).get("mcp_servers")))
    except FileNotFoundError:
        status = "ABSENT"
    except (OSError, ValueError):
        print(f"UNKNOWN Codex config.toml chrome-devtools-mcp ({cli_reason}; unreadable or invalid config)")
        return
    print(status, "Codex config.toml chrome-devtools-mcp")

def antigravity_registered():
    return registered(read_json(home / ".gemini/config/mcp_config.json").get("mcpServers"))

def probe_files(label, *checks):
    # A confirmed registration in either scope is enough. Report absence only
    # when all scopes were readable or missing.
    status = "ABSENT"
    for check in checks:
        try:
            if check():
                status = "PRESENT"
                break
        except FileNotFoundError:
            continue
        except (OSError, ValueError, AttributeError, TypeError):
            status = "UNKNOWN"
    reason = " (unreadable or invalid config)" if status == "UNKNOWN" else ""
    print(status, label, "chrome-devtools-mcp" + reason)

probe_files(claude_label, claude_user_registered, claude_project_registered)
probe_codex()
probe_files(antigravity_label, antigravity_registered)
PY
then
    printf 'UNKNOWN %s\n' "$claude_label chrome-devtools-mcp" \
        'Codex chrome-devtools-mcp (Python 3 unavailable or probe failed)' \
        "$antigravity_label chrome-devtools-mcp"
fi

printf '%s\n' 'Static presence and registration only. Verify live connectivity, Dia identity and available tools in the current host session.'
exit 0
