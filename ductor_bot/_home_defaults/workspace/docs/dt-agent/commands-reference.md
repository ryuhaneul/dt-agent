# Commands reference

One place for every command surface of DT Agent. Settings are in [config-reference.md](config-reference.md); how things work is in [INDEX.md](INDEX.md).

## Chat commands

Typed in the chat (Telegram `/cmd`; Matrix also `!cmd`). They are chat messages, not shell commands. Which handler runs a command is fixed in code (`ductor_bot/messenger/commands.py`): direct (transport), orchestrator, or multi-agent (main only, needs the supervisor).

| Command | Purpose |
|---|---|
| `/start` | Welcome text with auth status and quick-start buttons |
| `/help` | Command overview |
| `/info` | Version and project info |
| `/new` | Reset the configured default-provider session for this chat/topic |
| `/reset` | Reset the currently active provider's session |
| `/stop` | Abort the running turn |
| `/interrupt` | Soft interrupt (SIGINT) of the active CLI turn |
| `/stop_all` | Abort work across all agents (supervisor) |
| `/model [name]` | Select model/provider; without an argument shows the selector |
| `/effort` | Select the provider's reasoning effort |
| `/autocompact` | Telegram: set topic or independent agent-global automatic compaction; default/off or 100000–1000000 tokens, two-minute private input ownership and `/cancel`; unsupported providers are shown |
| `/status` | Session, model and runtime status |
| `/version` | Installed release version |
| `/usage` | Telegram, all bots: read-only usage; Claude shows the last value from normal runs, Codex is queried on request, Grok is unsupported |
| `/accounts` | Telegram, main only: manage Claude slots and show each slot's last saved usage |
| `/memory` | Show main memory |
| `/session [prompt]` | Start a named background session (optional `@provider/model` directive); no argument shows help |
| `/sessions` | List and manage named sessions |
| `/tasks` | Background task list and management |
| `/cron` | Scheduled job overview |
| `/agent_commands` | Explain the multi-agent system and list its commands |
| `/showfiles` | Browse workspace files |
| `/diagnose` | Runtime diagnostics |
| `/secret list/set/delete/cancel` | Main Telegram allowed-user DM: manage tool secrets; values only in private input requests or the webchat modal |
| `/masterkey status/setup/unlock/lock/change/ttl/cancel` | Main Telegram bot, allowed-user DM only: manage the tool-store master key; keys only through private input requests |
| `/restart` | Restart this agent (interrupts running work) |
| `/where` | Telegram group management: show where the bot is a member |
| `/leave` | Telegram group management: leave a group |
| `/agents` | Main only: agent overview |
| `/agent_start NAME` | Main only: start a configured agent |
| `/agent_stop NAME` | Main only: stop an agent |
| `/agent_restart NAME` | Main only: restart an agent |

Details: [modules/bot.md](modules/bot.md) (Telegram), [modules/orchestrator.md](modules/orchestrator.md), [modules/multiagent.md](modules/multiagent.md).

## ductor CLI

Inside the bot container: `ductor` (no arguments) starts the configured bot, `ductor --help` / `ductor help` prints usage, `ductor --version` prints the version, `-v` / `--verbose` turns on verbose logging, `ductor status` shows bot status, paths and agents, and `ductor agents [list|add NAME|remove NAME]` manages sub-agents (the add scaffold is interactive and Telegram-focused; edit `agents.json` for headless or Matrix agents). Never start a second no-argument `ductor` process against an active home. Details: [modules/cli_commands.md](modules/cli_commands.md).

| Command | Purpose |
|---|---|
| `ductor chat-log status` | Recording validation, history and queue counts |
| `ductor chat-log import [--dry-run] [--undo]` | Import Claude/Codex transcripts, preview or undo imported entries |
| `ductor chat-log prune --older-than N [--backups] [--dry-run]` | Clean old history and terminal/quarantined queue files; optionally edit backups |
| `ductor webchat set-password` | Reset password (12+ characters), revoke sessions and discard TOTP (reenrollment required) |
| `ductor webchat reset-totp` / `clear-credentials` | Reset enrollment or remove password/TOTP credentials, revoke sessions |
| `ductor webchat check-config [--json]` | Validate recording/web settings; validation errors exit 1 |

Actual import/undo requires active recording; manual prune works when recording is
off. Both features default to off and activate for main with Telegram only; web
requires recording. Settings need a bot restart; credential maintenance does not.
See [history and retention](modules/chat_log.md) and [web chat](modules/webchat.md).

## Host scripts (operator only)

These run on the host in the repository checkout, not inside the agent container; an agent cannot run them. Running host scripts is the operator's job: ask the operator to run them.

| Script | Purpose |
|---|---|
| `scripts/onboard.sh` / `onboard.py` | First-time (or repeat) setup: writes config, env files, Compose override; every option is in the onboarding options table of `installation.md` |
| `scripts/login.sh [provider]` | Log a provider CLI (claude, codex, gemini, grok) in inside the running container; `claude [slot]` for extra Claude accounts |
| `scripts/logout.sh [provider]` | Log out; Claude slot options `--list`, `--disable SLOT`, `--remove SLOT` |
| `scripts/status.sh` | Container and CLI-auth probes |
| `python3 scripts/webchat.py up/down/status` | Start/configure, stop or inspect web app and NPMplus/CrowdSec gateway; `down --purge` also deletes gateway volumes/state |
| `scripts/rebuild.sh` | Rebuild images and recreate containers without pulling source |
| `scripts/update.sh` | Switch the checkout to a release tag (latest by default), rebuild and swap containers |
| `scripts/vendor_micromark.sh` | Regenerate the pinned micromark/GFM browser bundle and bundled license notices (maintainer tool) |
| `scripts/verify-clean-clone.sh` | Isolated verification of a committed ref (developer tool) |

Details: [installation.md](installation.md).

## Workspace tools

Run from the agent workspace with `python3 tools/<dir>/<script>`; each directory has a `CLAUDE.md` / `AGENTS.md` / `GEMINI.md` with full usage. Output is mostly JSON.

| Directory | Scripts | Purpose |
|---|---|---|
| `tools/cron_tools/` | `cron_add.py`, `cron_edit.py`, `cron_list.py`, `cron_remove.py`, `cron_time.py`, `cron_check_secrets.py` | Scheduled jobs and their task folders |
| `tools/webhook_tools/` | `webhook_add.py`, `webhook_edit.py`, `webhook_list.py`, `webhook_remove.py`, `webhook_rotate_token.py`, `webhook_test.py` | Incoming HTTP triggers |
| `tools/task_tools/` | `create_task.py`, `resume_task.py`, `list_tasks.py`, `cancel_task.py`, `delete_task.py`, `ask_parent.py` | Background tasks (delegate long work, follow up, ask the parent) |
| `tools/agent_tools/` | `ask_agent.py`, `ask_agent_async.py`, `create_agent.py`, `list_agents.py`, `remove_agent.py`, `edit_shared_knowledge.py` | Sub-agents, delegation and shared knowledge (`create_agent.py`, `remove_agent.py`, `list_agents.py` are management tools operated from main: an operating convention, not a separate caller permission check) |
| `tools/memory_tools/` | `memory_search.py`, `memory_lint.py`, `memory_parser.py` | Memory wiki search and lint; `memory_search.py --docs` searches this reference |
| `tools/media_tools/` | `file_info.py`, `list_files.py`, `process_video.py`, `read_document.py`, `transcribe_audio.py` | Received media and documents |
| `tools/browser_tools/` | `browser.py`, `fill_secret.py` | Browser container control (screenshots, browsing); `fill_secret.py` fills a form field from a stored secret |
| `tools/github_tools/` | `totp.py` | One-time codes from a stored seed; `tools/git_push.py` and `tools/git_credential_from_ductor_env.sh` push to GitHub over HTTPS with a stored token; `tools/github_api.py` handles JSON REST calls and is imported, not run as a command |
| `tools/secret_tools/` | `secret_status.py` | Value-free tool-store state, TTL and remaining time |
| `tools/user_tools/` | your own scripts | User-owned, never overwritten |

Tool scripts are framework-managed: edits to bundled tool scripts are replaced on update (a `.bak` copy is kept). Put your own scripts in `tools/user_tools/`.
