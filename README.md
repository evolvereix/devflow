# devflow

Claude Code, Codex, and Google Antigravity share the workflows in the `devflow` plugin. `devflow-cli` manages local sessions and plugin skills for all three clients.

[简体中文](README.zh-CN.md)

> **Warning:** `session purge` and `session gc` permanently delete local session data, and it can't be recovered. Preview with `--dry-run` first. devflow has been used on both macOS and Linux.

## Run locally

From the repository root:

```sh
./bin/devflow-cli --help
./bin/devflow-cli skill validate --all
./bin/devflow-cli session list --since 7d
```

Use `session list --agent antigravity` to list sessions under `~/.gemini/{antigravity,antigravity-cli,antigravity-ide}` and `session refresh --app antigravity` to refresh the Antigravity session list.

See [devflow-cli commands](docs/cli.md) for what each command does, when to use it, and what to watch for.

To use the command by name in the current shell, run `export PATH="$PWD/bin:$PATH"` from the repository root. Run `python3 build-cli.py` to build a single-file executable at `dist/devflow-cli`. It requires Python 3.9 or later. Session commands and `skill sync` work outside the repository. Run the bundled `skill validate`, `skill new`, and `skill pack` commands from the root of a devflow checkout.

## Install

Installing `devflow-cli` also installs the plugin for each detected client (Claude Code, Codex, or Antigravity). Clone the repository over HTTPS and run the installer.

```sh
install_dir="$(mktemp -d "${TMPDIR:-/tmp}/devflow-install.XXXXXX")" &&
git clone https://github.com/evolvereix/devflow.git "$install_dir/devflow" &&
bash "$install_dir/devflow/install.sh"
```

`install.sh` clones its repository's `origin` to `~/.devflow/source`, installs the command at `~/.devflow/bin/devflow-cli`, and runs `devflow-cli plugin install`. Claude Code and Codex register this checkout as the `evolvereix` marketplace and install `devflow@evolvereix`. Antigravity installs `plugins/devflow` directly through `agy`. If none of `claude`, `codex`, or `agy` is found, the script prints a note and completes the CLI install. Pass `--no-plugin` to install only the CLI.

Day to day:

```sh
devflow-cli doctor            # one-stop health check across plugins, skills, rules, and sessions
devflow-cli session list      # list sessions across all three clients with quick commands
devflow-cli session show <ID> # inspect one session by short prefix (resume with session resume <ID>)
devflow-cli skill list        # inspect personal skills and sync status across clients
devflow-cli update            # update the CLI and the plugin; add --cli-only for the CLI alone
devflow-cli plugin status     # show plugin status and versions across all three clients
devflow-cli guide             # scenario cheat sheet; shell completions via completion <zsh|bash|fish>
```

Open a new session after installing or updating. The plugin includes workflows for plan review, blind-spot checks, delegation, Chinese writing polish, and browser routing. See the [skills directory](plugins/devflow/skills/) for inputs and dependencies. Read the [skill design guide](docs/skill-design.md) (in Chinese) before adding or changing a skill.

### Install the plugin manually, without the CLI

**Claude Code**

```sh
claude plugin marketplace add https://github.com/evolvereix/devflow.git
claude plugin install devflow@evolvereix

# Update
claude plugin marketplace update evolvereix
claude plugin update devflow@evolvereix
```

**Codex**

```sh
codex plugin marketplace add https://github.com/evolvereix/devflow.git
codex plugin add devflow@evolvereix

# Update
codex plugin marketplace upgrade evolvereix
codex plugin add devflow@evolvereix
```

To use your working copy with either marketplace command above, replace the repository URL with the repository root, `"$PWD"`. Codex cannot run `marketplace upgrade` on a marketplace registered this way, so update by rerunning `codex plugin add devflow@evolvereix` alone.

If a registered `evolvereix` marketplace points to a different source, `devflow-cli plugin install` prints the command to remove it. Remove it and run the install again.

**Antigravity**

Run this command from the repository root. It copies the plugin to `~/.gemini/config/plugins/devflow`, which Antigravity 2.0, Antigravity IDE, and `agy` share. After updating the checkout, rerun the same command to replace the plugin and preserve its enabled setting.

```sh
agy plugin install ./plugins/devflow
```

If you previously imported the plugin from Claude Code, run `agy plugin uninstall devflow` before installing the native version.

## Using the skills

### How to invoke

| Client | Syntax | Example |
|---|---|---|
| Claude Code | `/devflow:<skill> [args]` | `/devflow:plan-review add retries to upload requests` |
| Codex | `$<skill> [args]` | `$plan-review add retries to upload requests` |
| Antigravity (`agy`) | `/devflow:<skill> [args]` | `/devflow:plan-review add retries to upload requests` |

The model can load `browser-routing` automatically when using a signed-in default browser session or an existing tab, attaching remote debugging to the default browser, handling a native browser tool failure, or delegating any of these tasks. Public and local pages the host can handle directly don't need it. Invoke the other four skills explicitly as shown above.

### Skills

| Skill | Purpose | Arguments | Notes |
|---|---|---|---|
| `plan-review` | Researches, then proposes a plan for review without changing code | Task description | |
| `delegate` | Switches to orchestration mode: the main agent only clarifies, splits, dispatches, and accepts work, and may make changes of a few lines itself | Task description | |
| `blindspot` | Reports what the agent is least sure of and what you may have missed | None | |
| `polish` | Polishes Chinese writing | Draft text or rough notes | |
| `browser-routing` | Picks a browser based on whether the page needs sign-in and sets safety rules for chrome-devtools-mcp | Loads automatically when needed | Add one line to your global instructions; see "Optional configuration" below |

Each skill's inputs and dependencies are in the `SKILL.md` in its directory.

### Optional configuration

The skills work without changes to any agent configuration file. Add the following only if you need them.

**Load `browser-routing` reliably.** Add one line to your global instructions that says when to load it. For Antigravity, use `browser-routing` as shown in the table below:

| Client | Global instructions file | Skill name |
|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` | `devflow:browser-routing` |
| Codex | `~/.codex/AGENTS.md` | `devflow:browser-routing` |
| Antigravity | `~/.gemini/config/AGENTS.md` | `browser-routing` |

```markdown
- Load the `devflow:browser-routing` skill before you use my default browser session or an existing tab, attach remote debugging such as chrome-devtools-mcp to my browser, work around a native browser tool that failed, or delegate a browser task with any of these needs.
```

Pages that need your sign-in open in your system default browser. To use a different browser, add a line before it, for example `- Dia is my default browser and holds my signed-in sessions. For pages that need my sign-in, use Dia.`

**Connect chrome-devtools-mcp.** Configure it only when an agent needs to control the browser you are signed in to. See the [chrome-devtools-mcp guide](plugins/devflow/skills/browser-routing/references/chrome-devtools-mcp.md) for the connection steps and safety rules.

`delegate` reads your existing global instructions and the project's `CLAUDE.md` and `AGENTS.md`, so it needs no extra configuration.

### Personal skills

Keep personal skills in `~/.agents/skills`, where Codex and Antigravity read them directly. To use the same skills in Claude Code, preview the changes with `devflow-cli skill sync --dry-run`, then run `devflow-cli skill sync` to create a symlink for each skill under `~/.claude/skills`. See [skill sync](docs/cli.md#skill-sync).

## Versions

The CLI and the plugin share one unified version. When cutting a release, bump `lib/_version.py` together with the three manifests under `plugins/devflow/` (`.claude-plugin/plugin.json`, `.codex-plugin/plugin.json`, and `.antigravity-plugin/plugin.json`). Claude Code uses the `plugin.json` version to distribute skill updates.

## Verification

`skill validate --all` checks the skill files, verifies that the name, version, and description agree across all three plugin manifests, and enforces parity with `lib/_version.py`.

```sh
bash -n install.sh
./bin/devflow-cli skill validate --all
python3 -m unittest discover -s tests -p 'test_*.py'
python3 build-cli.py
./dist/devflow-cli --version
```

## License

Released under the [Apache License 2.0](LICENSE). Copyright 2026 evolvereix.
