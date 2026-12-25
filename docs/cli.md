# devflow-cli commands

`devflow-cli` manages local sessions and installs and updates the `devflow` plugin for Claude Code, Codex, and Google Antigravity. It also updates itself and maintains the skills in this repository. Run `devflow-cli <command> -h` for the full list of options.

[简体中文](cli.zh-CN.md) · [Back to README](../README.md)

## Commands at a glance

| Command | What it does | What it changes |
| --- | --- | --- |
| [`session list`](#session-list) | Lists local sessions by project or agent with brand-colored badges and contextual quick commands | Read-only |
| [`session show`](#session-show) | Inspects full details for one session (supports short UUID prefixes) | Read-only |
| [`session resume`](#session-resume) | Resumes a session in its native client with working directory and Codex profile (`--dry-run --json` supported) | Launches client |
| [`session purge`](#session-purge) | Permanently deletes sessions and their local residue (`--dry-run --json` supported) | Deletes files and database rows; no undo |
| [`session gc`](#session-gc) | Reclaims orphaned session residue and stale caches (`--dry-run --json` supported) | Deletes files and database rows; no undo |
| [`session set-provider`](#session-set-provider) | Rewrites the model provider stored in Codex sessions | Rewrites Codex session records |
| [`session refresh`](#session-refresh) | Brings a desktop app's session list back in line with the source of truth | Clears desktop app caches only |
| [`plugin install`](#plugin-install) | Installs the plugin in detected clients | Installs the plugin and registers a marketplace in Claude Code and Codex |
| [`plugin status`](#plugin-status) | Shows install state and versions (`--json` supported) | Read-only |
| [`plugin update`](#plugin-update) | Updates the installed plugin to the repository version | Updates the installed plugin |
| [`plugin uninstall`](#plugin-uninstall) | Uninstalls the plugin from clients | Removes the plugin and, in Claude Code and Codex, a marketplace registration that points to this repository |
| [`skill list`](#skill-list) | Lists personal skills and sync status across Claude Code, Codex, and Antigravity (`--json` supported) | Read-only |
| [`skill sync`](#skill-sync) | Makes shared personal skills available to Claude Code (`--json` supported) | Creates per-skill symlinks and removes stale managed links |
| [`doctor`](#doctor) | One-stop health check across plugins, personal skills, global instructions, and sessions (`--json` / `--strict` supported) | Read-only |
| [`update`](#update-updating-the-cli) | Updates the CLI and, by default, the plugin (`--check --json` supported) | Fast-forwards the CLI's Git checkout, then updates the plugin |
| [`repo validate`](#repo-maintaining-this-repository) | Validates skill directories and plugin manifests (`skill validate` alias kept; `--json` supported) | Read-only |
| [`repo new`](#repo-maintaining-this-repository) | Creates a skill from a template (`skill new` alias kept) | Creates a directory in the repository |
| [`repo pack`](#repo-maintaining-this-repository) | Packs a skill for people who don't install the plugin (`skill pack` alias kept) | Writes archives to `dist/skills/` |
| `guide [DOMAIN]` | Task-oriented command cheat sheet | Read-only |
| `completion <SHELL>` | Outputs `zsh`, `bash`, or `fish` completion scripts | Read-only |
| `help [CMD...]` | Shows help for any command or subcommand | Read-only |

Help is layered progressively: `devflow-cli --help` lists top-level commands, `devflow-cli <domain> --help` lists all subcommands in that domain followed by key examples, and `devflow-cli <domain> <cmd> --help` shows grouped options. Run `devflow-cli guide` for a scenario cheat sheet. Mistyped commands or choice values receive "did you mean" suggestions, `--no-color` disables color anywhere on the command line, and closed downstream pipes (e.g., `| head`) exit cleanly without tracebacks.

## Shared conventions

**Choosing a client.** Use `--agent claude`, `--agent codex`, or `--agent antigravity` with `session list`, `session gc`, `plugin install`, or `plugin uninstall` to select a client; repeat it to select several (`--agent claude --agent codex`). `session purge` deletes sessions permanently and accepts one agent per command. Installation and removal default to all detected clients. `plugin status` always lists all clients. `plugin update` updates every client that has the plugin installed.

**Filtering sessions.** `session list`, `session purge`, and `session set-provider` share these filters, which can be combined:

| Option | Meaning |
| --- | --- |
| `--project NAME_OR_PATH` | Exact project name or full root path as shown by `session list`. When several projects share a name, give the full path. Repeat it (`--project A --project B`) to select sessions in any of the projects; comma-separated values are not supported. |
| `--profile PROFILE` | Exact profile name as shown by `session list`; use `-` for sessions without a profile |
| `--provider PROVIDER` | Exact model provider stored in a Codex session, for example `openai`. In `set-provider` it is `--from-provider`, because `--provider` there is the new value. |
| `--visibility VISIBILITY` | Filter by visibility; values below |
| `--since AGE` | Only sessions updated within `Nd`, `Nh`, or `Nm`, for example `7d` |
| `--older-than AGE` | Only sessions not updated for at least `Nd`, `Nh`, or `Nm`, for example `30d` |
| `-q`, `--query TEXT` | Case-insensitive substring match against title, previews, path, or session id |
| `--limit N` | At most N sessions per agent, newest first |

**Short ID prefixes.** `session show` and `session resume` accept a unique hex prefix of at least 4 characters. Mutating commands (`session purge`, `session set-provider`, `--keep`) require at least 8 characters, fail closed if any candidate store cannot be read, and `session purge` prints the full resolved ID and asks for confirmation whenever a prefix is used.

**Profile and provider.** A profile is the configuration Codex was started with (`~/.codex/<name>.config.toml`). It comes from the session record, the `--profile` argument of a running process, or a unique match on the provider; otherwise it shows as `-`. The provider is the model provider name stored in the session, and only Codex sessions have one. The two are shown separately: `openai` is a provider, not a profile.

**Session visibility.** `--visibility` accepts `cli`, `desktop`, `cloud`, and `desktop-deleted` (legacy values `local-only`, `desktop+local`, and `cloud+local` remain accepted):

| Display label | `--visibility` value | Meaning |
| --- | --- | --- |
| `CLI` | `cli` (`local-only`) | Only visible in the local CLI; not shown in the desktop app's list |
| `Desktop` | `desktop` (`desktop+local`) | Shown in the desktop app's list with local storage |
| `Cloud` | `cloud` (`cloud+local`) | A Codex session synced to the ChatGPT cloud |
| `desktop-deleted` | `desktop-deleted` | A Claude session deleted in Claude Desktop whose CLI transcript is still on disk |

Visibility comes from local caches; `local-only` is not a live check against the cloud.

**Preview before deleting.** `session purge` and `session gc` delete immediately with no undo, so add `--dry-run` first to see what they would touch. For bulk deletion (`purge --agent` without ids, `--all`, or `--desktop-deleted`), a terminal session shows the count and asks `[y/N]`. Scripts and pipes have no terminal to ask, so they must pass `--yes` or the command refuses. Deleting by id needs no confirmation.

**Exit codes.** `0` success; `1` error (the message starts with `error:`); `2` from `session purge` when files still mention a deleted session id (each is listed), or when something could not be deleted or read back to confirm; `130` interrupted with Ctrl-C. When a command quit a desktop app for cleanup (`--force`, `--restart-app`) and then fails to reopen it, it only prints `warning: cannot open <App>; open it manually`; the exit code is unchanged and errors from the cleanup itself are not masked.

## session: local sessions

Claude Code and Codex sessions default to `~/.claude` and `~/.codex`, respectively. Override these with `CLAUDE_CONFIG_DIR` and `CODEX_HOME`. Antigravity stores sessions under `~/.gemini/{antigravity,antigravity-cli,antigravity-ide}`. Use `--agent antigravity` to list sessions across these three directories.

### session list

Lists sessions grouped by project by default (or by client with `--group-by agent`) and ordered by recency (or disk size with `--sort size`). Each session highlights its exact product on the first line using TrueColor brand colors with automatic 256-color fallback, bold for Desktop/Cloud sessions and regular weight for CLI-only sessions:
- Claude coral-terracotta `#E5633A`: `[claude]` (Desktop) / `[claude-code]` (CLI or `desktop-deleted`)
- Codex cosmic indigo-violet `#5B35D5`: `[chatgpt]` (Desktop / Cloud) / `[codex]` (CLI)
- Antigravity sky blue `#1A88E8`: `[antigravity]` (Desktop) / `[antigravity-ide]` (IDE) / `[antigravity-cli]` (CLI)

The second line keeps only the session id on the left (avoiding redundant `Desktop`/`CLI` labels) and right-aligns incremental metadata (`subagent` count, history snapshots, `Cloud`, `desktop-deleted`, `[archived]`) with the size on the first line; Codex-only `profile` and `provider` metadata appear on a dedicated third line when present so wide lines never truncate. Sub-agents and Claude Desktop rewind history snapshots are folded by default; `--include-subagents` expands sub-agents in a tree, `--verbose` adds profile source, snapshot ids, and previews, and `--json` emits structured output (including `product`, `visibility_label`, `surface`, `is_subagent`, `parent_id`, `subagent_count`, `subagent_ids`, `prior_session_count`, and `prior_session_ids`).

The footer renders an aligned two-column **Quick Commands** (`快捷命令`) panel tailored to your active query:
- Always surfaces real diagnostics first (`desktop-deleted` Claude ghosts, orphaned residue, undefined Codex `model_provider`);
- In browse mode, offers copy-pasteable commands for the heaviest project, grouping by agent/project, dominant client, CLI-only view, expanding folded sub-agents, keyword search, and safe ID-targeted preview purge (`session purge --dry-run <ID>`) without ever pushing blanket per-agent deletion;
- In Codex views, surfaces a ready-to-run `session set-provider` migration command for the active `profile` / `provider`;
- For narrowed filters, suggests matching `session purge --agent ... --dry-run` commands; for an exact single-session match, fills in the collision-free short prefix for `show` / `resume` / `purge --dry-run`; for empty results, suggests progressive filter relaxation.

```sh
devflow-cli session list --since 7d
devflow-cli session list --group-by agent --sort size
devflow-cli session list --older-than 30d
devflow-cli session list -q Meego
devflow-cli session list --include-subagents
devflow-cli session list --project devflow --json
```

### session show

Shows full details for a single session: client and surface, visibility, timestamp, size, project/working directory, storage path, Codex profile/provider validation, sub-agent tree, rewind history snapshots, previews, and copyable resume/dry-run purge commands. Supports unique short prefixes and `--json`.

```sh
devflow-cli session show 829f193c
devflow-cli session show 01a2ca90 --json
```

### session resume

Resolves a session id or unique short prefix, switches to its working directory if present, and launches the native client (`claude --resume <id>`, `codex [--profile <p>] resume <id>`, or `agy --resume <id>`). Pass `--dry-run` to print the command without launching it, or `--dry-run --json` for structured output.

```sh
devflow-cli session resume 01a2ca90
devflow-cli session resume 829f193c --dry-run
devflow-cli session resume 829f193c --dry-run --json
```

### session purge

Deletes sessions completely: transcript files, SQLite rows, desktop app caches, and residue in logs. Choose targets in one of three ways:

- Give session ids (a UUID or a `codex://threads/<uuid>` link), mixing agents if needed.
- Give `--agent` with filters to delete that agent's matching unarchived sessions (and `--keep` to spare individual main sessions along with their sub-agents). Add `--all` to include archived sessions. A session is kept, with a notice, if it has several transcripts with the same id and only some of them match.
- Give `--desktop-deleted` to delete Claude Code sessions that were deleted in Claude Desktop but can still be resumed from the CLI. A session is kept, with a notice, if another transcript with the same id was not deleted in Claude Desktop.

Sub-agent sessions spawned by a main session are deleted together with their main session across all three clients, and Claude Desktop rewind history snapshots are removed together with their active session; `--dry-run` lists them in a tree and bulk confirmation includes the sub-agent and history snapshot counts. To remove a single Codex or Antigravity sub-agent (or an individual history snapshot) without its main session, pass that id directly. Keeping a main session with `--keep` also protects its sub-agents and rewind history snapshots. Codex attached/forked threads and Antigravity cloned/forked conversations are kept intact as independent sessions.

Deleting Codex sessions is refused while ChatGPT is running, and deleting Antigravity sessions is refused while Antigravity or Antigravity IDE is running; `--force` quits the app, deletes, and reopens it. When other processes hold target files open, `--terminate-holders` ends them (never the CLI itself or its parents). On Linux, processes the CLI has no permission to inspect (other users' or protected ones) are skipped with a warning; if one of them is an agent client running as the current user, deletion is refused.

Only the target session's own content is deleted. Other sessions that mention its id keep their text and are listed at the end. Two kinds of content can't be separated and are removed as whole lines or files: log lines that mention the id, and files in the Antigravity apps' browser caches that contain it (such a file may also cache content from other sessions; the app regenerates it when needed).

```sh
devflow-cli session purge --agent codex --dry-run    # see what would be deleted
devflow-cli session purge 01a01234-... 5e2b...
devflow-cli session purge --all --agent claude --keep <ID>
devflow-cli session purge --agent claude --project api --project web --dry-run   # several projects at once
```

### session gc

Reclaims residue that `purge` can't reach, in two groups: files and records whose session no longer exists (reclaimed by default), and time-based caches and logs (reclaimed only with `--older-than`). It never touches existing sessions, transcripts, audit records, or any source of truth. Items held open by another process are skipped with a warning.

While ChatGPT is running, cleanup of the Codex databases and the desktop state files (`.codex-global-state.json` / `.sqlite`) is skipped (a read-only estimate runs first, and the warning appears only if there is something to clean); while Antigravity or Antigravity IDE is running, the caches they hold are skipped. `--force` first quits the apps that actually block cleanup and reopens them after the run (even if it fails); apps that block nothing are left alone. If an app fails to quit, the command reports an error and exits with code 1 without cleaning up. `--force --dry-run` quits nothing and only reports which apps a real run would quit and reopen. Items skipped because Claude Desktop is running are not affected by `--force`.

When it cannot tell whether a session still exists, the related cleanup is skipped with a `warning:`. Common causes:

- a session database is missing or unreadable, or a session directory can't be read;
- a running Claude Code session has an incomplete registration;
- the working directory of a Codex session can't be determined, or the desktop state files can't be read (affects project-less working directories under `~/Documents/Codex`);
- any ChatGPT conversation list has not finished syncing (affects `visualizations/`, project-less working directories, and their state references);
- an Antigravity data directory has no `conversations` directory;
- `CLAUDE_CONFIG_DIR` is not `~/.claude` (affects the Claude Desktop panel and temporary directories that all config directories share).

When there is confirmed to be no ChatGPT cloud list (no catalog database exists, or a recognized catalog schema confirms that no ChatGPT host is registered), local orphan records and project-less working directories are cleaned up as usual. If the list is incomplete, unreadable, or otherwise cannot be confirmed, cleanup that depends on cloud conversation ids is skipped and registered output directories are kept.

Each item is checked again right before it is deleted: that it still has no owner, or for time-based items that it is still old enough. Content reached through a symlink that leads outside its storage directory is not deleted.

```sh
devflow-cli session gc --dry-run
devflow-cli session gc --agent codex --older-than 30d
devflow-cli session gc --force   # ChatGPT is running: quit → reclaim → reopen
```

### session set-provider

Rewrites the model provider stored in Codex sessions. Use it when ChatGPT Desktop reports that a provider can't be found. It updates the Codex session store, the desktop catalog, and the rollout file headers together, along with any sub-agents spawned by the selected threads. If a write fails, the changes already made are undone; values that another program changed meanwhile are kept. The target provider (`--provider`, default `openai`) must be defined in the current Codex configuration; when it is defined in a profile config file, name that profile with `--provider-profile`. Select sessions by id or with filters such as `--from-provider` (the provider stored now) and `--profile`, not both. Without `--provider-profile`, the CLI looks for the target provider in the main `config.toml` first and otherwise uses the one profile that defines it. When the provider is defined only in a profile, ChatGPT Desktop and plain `codex resume` can't open the changed sessions; use `codex --profile <name> resume <id>`. Quit ChatGPT first, or pass `--force` to quit and reopen it automatically.

```sh
devflow-cli session set-provider 01a01234-...
devflow-cli session set-provider --from-provider openai --provider custom   # move openai sessions to custom
devflow-cli session set-provider --profile custom --provider openai         # move them back
```

### session refresh

Clears caches only and never touches the source of truth. `--app chatgpt` clears ChatGPT Desktop's conversation-list cache so it reloads from the cloud. Conversation contents are kept. `--app claude-desktop` removes Claude Desktop panel entries whose CLI transcript is gone, and lists sessions deleted in Claude Desktop that the CLI can still resume, pointing to `session purge --desktop-deleted`. `--app antigravity` refreshes Antigravity's local session list. On macOS, `--restart-app` quits the app first and reopens it after the refresh.

```sh
devflow-cli session refresh --app chatgpt --restart-app
devflow-cli session refresh --app claude-desktop
devflow-cli session refresh --app antigravity
```

## plugin: installing and updating the plugin

Plugin commands use the checkout the CLI runs from (`~/.devflow/source` after installing with `install.sh`). Claude Code and Codex register the checkout as a marketplace. The marketplace name `evolvereix` and plugin ID `devflow@evolvereix` come from `.claude-plugin/marketplace.json`. Antigravity uses `agy` to install `devflow` directly from the plugin directory. The standalone CLI omits the plugin, so plugin commands require the source checkout.

### plugin install

Installs in all detected clients by default. Reruns skip plugins already installed from the same source. If `evolvereix` in Claude Code or Codex points to a different source, the command prints the command to remove that registration.

Use `devflow-cli plugin install --agent antigravity` to target Antigravity alone. For a manual install, run `agy plugin install ./plugins/devflow` from the repository root. It copies the plugin to `~/.gemini/config/plugins/devflow`, which Antigravity 2.0, Antigravity IDE, and `agy` share. If a plugin of the same name was imported from another source such as `claude-code`, run `agy plugin uninstall devflow` before installing the native plugin.

### plugin status

Shows each client's detection result, plugin installation status, installed version, and repository version (`--json` supported). For Claude Code and Codex it also shows the marketplace registration and flags a source that differs from the checkout. For Antigravity it identifies plugins imported from another source.

### plugin update

Updates the installed plugin to the repository version in clients that already have it. Claude Code runs `marketplace update` and `plugin update`. Codex reruns `plugin add` for a local-directory marketplace and runs `marketplace upgrade` followed by `plugin add` for a Git marketplace. Antigravity reruns `agy plugin install <plugin-directory>` to replace the plugin in place, preserving its enabled setting. If the plugin was imported from another source, only the Antigravity update fails due to the conflict. To switch to the native plugin, run `agy plugin uninstall devflow` followed by `devflow-cli plugin install`.

### plugin uninstall

Claude Code and Codex uninstall the plugin and then remove the marketplace registration if it points to the current repository. A marketplace of the same name from another source is kept, and the command to remove it by hand is printed. In Claude Code, only user-scope installs are handled, and the marketplace is kept while the plugin is still installed in project or local scope. Antigravity runs `agy plugin uninstall devflow`. Clients skip plugins that are already absent.

```sh
devflow-cli plugin install --agent codex
devflow-cli plugin status
devflow-cli plugin update
```

## update: updating the CLI

Fetches `origin` in the CLI's Git checkout and fast-forwards, then runs `plugin update` by default.

| Option | Effect |
| --- | --- |
| `--check` | Only reports whether the CLI and the plugin have updates; leaves the code and installed plugins alone. Runs `git fetch` (supports `--json`) |
| `--dry-run` | Only prints the planned steps, including the plugin update commands |
| `--cli-only` | Updates the CLI and leaves the plugin alone |
| `--ref REF` | Updates to a branch or tag. Defaults to the current upstream branch, or the default branch of `origin` when there is no upstream. |
| `--force` | Discards local changes and resets to the remote |
| `--json` | With `--check`, emits structured JSON |

The update is refused when the working tree has uncommitted changes. Afterward the new code runs `--version` as a self-check and prints a rollback command if that fails. The single-file CLI can't update itself; rebuild it instead.

## doctor

One-stop read-only health check across Claude Code, Codex, and Antigravity: reports runtime environment (CLI version, Python version, OS, install mode), plugin versions and source conflicts (recognizing dev checkouts), personal skill sync status, global instruction drift (`CLAUDE.md` / `AGENTS.md` / `GEMINI.md`), session disk usage, per-agent orphaned residue, `desktop-deleted` transcripts, and undefined Codex providers, followed by copy-pasteable quick commands. Pass `--strict` to exit with code `1` when any warning is present.

```sh
devflow-cli doctor
devflow-cli doctor --json
devflow-cli doctor --strict
```

## skill: inspecting and syncing personal skills

`skill list` and `skill sync` manage your local personal skills across clients. Repository authoring commands are grouped under `devflow-cli repo` while preserving `skill validate`, `skill new`, and `skill pack` as aliases.

### skill list

Scans `~/.agents/skills`, `~/.claude/skills`, and `~/.gemini/config/skills` and shows a cross-client visibility matrix, sync state, conflicts, and broken links (`--json` supported).

```sh
devflow-cli skill list
devflow-cli skill list --json
```

### skill sync

Codex and Antigravity read `~/.agents/skills` directly. `devflow-cli skill sync` scans its immediate entries and creates a symlink under `~/.claude/skills` with the same name as each eligible skill. An entry qualifies if its name does not start with `.` and it is a directory containing a `SKILL.md` file. Symlinks to such directories qualify too.

Sync manages links that point directly to entries in the source directory. It removes a managed link if its target no longer qualifies or its name differs from the target's name. If a file, directory, or symlink pointing elsewhere already occupies the destination, sync skips that entry. Set `AGENTS_SKILLS_DIR` to override the source directory or `CLAUDE_CONFIG_DIR` to place the links in the `skills/` subdirectory of another Claude Code configuration directory. Supports `--dry-run` and `--json`.

```sh
devflow-cli skill sync --dry-run          # preview link changes without writing
devflow-cli skill sync --dry-run --json   # JSON preview
devflow-cli skill sync                    # apply the changes
```

## repo: maintaining this repository

Run `devflow-cli repo <validate|new|pack>` from the root of a devflow checkout (backward-compatible `devflow-cli skill <validate|new|pack>` aliases remain supported).

### skill validate

Checks the `SKILL.md` frontmatter, skill and directory names, relative references, potentially private content (local paths or keys), and Codex `agents/openai.yaml` files under `plugins/*/skills/`. Invocation policies must agree and accept only unquoted `true` or `false`. If `SKILL.md` sets `disable-model-invocation: true`, provide `agents/openai.yaml` with `allow_implicit_invocation: false` under `policy`. Both clients allow implicit invocation by default.

Run `./bin/devflow-cli skill validate --all` before committing skill changes. With `--all`, validation also checks that each plugin's Claude Code, Codex, and Antigravity manifests agree on `name`, `version`, and `description`, and that the version matches `lib/_version.py`. It rejects unknown Antigravity fields and checks the author, default enabled state, logo path, and suggested prompts.

### skill new

Creates `plugins/<plugin>/skills/<skill-id>/` from a template under `templates/` (`generic` or `review`). The skill id must be kebab-case. Adding a skill to an existing plugin doesn't require changing `marketplace.json`, but does require bumping the plugin version. Read the [skill design guide](skill-design.md) (in Chinese) before creating one.

### skill pack

Packs skill directories into `.tar.gz` and `.zip` archives under `dist/skills/`, named with the plugin version, so you can hand a single skill to someone who doesn't install the plugin. Each archive holds the skill directory and the repository `LICENSE`. In a Git repository only tracked files are packed; hidden files never are, and each untracked file left out is reported. A skill that refers to files outside its directory or to files left out is refused, so run `git add` on new files first. Relative symlinks to files inside the directory are stored as copies of their targets.

```sh
./bin/devflow-cli skill validate --all
./bin/devflow-cli skill new --template review my-review
./bin/devflow-cli skill pack polish
```

## Environment variables

| Variable | Effect |
| --- | --- |
| `DEVFLOW_HOME` | Install root, `~/.devflow` by default; shared by `install.sh` and `update` |
| `DEVFLOW_REPO_URL`, `DEVFLOW_REF` | Repository and branch for `install.sh`; same as `--repo` and `--ref` |
| `DEVFLOW_NO_PLUGIN` | Any non-empty value other than `0` (for example `1`) makes `install.sh` install only the CLI; same as `--no-plugin` |
| `DEVFLOW_PROFILE` | Shell profile file that `install.sh` adds the PATH entry to; inferred from the current shell by default |
| `DEVFLOW_PLUGIN_TIMEOUT` | Timeout for `claude` / `codex` / `agy` plugin subprocess calls. Use a positive number of seconds. Defaults to `30`. |
| `AGENTS_SKILLS_DIR` | Source directory for `skill sync`, defaults to `~/.agents/skills` |
| `ANTIGRAVITY_GEMINI_DIR` | Base directory for Antigravity sessions, defaults to `~/.gemini`. Setting it limits discovery to the three standard session directories under that base. |
| `ANTIGRAVITY_APP_DATA_DIR` | With the default base directory, also scan this path if it differs from the three standard session directories. |
| `CLAUDE_CONFIG_DIR`, `CODEX_HOME` | Configuration directories used by Claude Code and Codex session commands, respectively. `skill sync` places links in `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills` |
| `NO_COLOR` | Any non-empty value turns off colored output (takes precedence over `CLICOLOR_FORCE` / `FORCE_COLOR`; also available via `--no-color`) |
| `CLICOLOR_FORCE`, `FORCE_COLOR` | Any non-empty value other than `0` forces colored output in pipes (for example with `less -R`) |
