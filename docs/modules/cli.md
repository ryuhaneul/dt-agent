# cli/


## Files

- `types.py`: `AgentRequest`, `AgentResponse`, `CLIResponse`
- `base.py`: `BaseCLI`, `CLIConfig`, subprocess helpers
- `service.py`: `CLIService` gateway for orchestrator
- `executor.py`: shared subprocess lifecycle helpers for provider wrappers
- `timeout_controller.py`: configurable timeout warnings + activity-based extension controller
- `model_cache.py`: shared base classes for provider model-cache persistence and refresh observers
- `claude_provider.py`: Claude subprocess wrapper
- `codex_provider.py`: Codex subprocess wrapper
- `gemini_provider.py`: Gemini subprocess wrapper
- `grok_provider.py`, `grok_events.py`: Grok Build wrapper and stream parser
- `claude_accounts.py`, `slot_rotation.py`: Claude slot authentication/cooldown rotation
- `claude_slots.py`: shared slot overview, priority changes, cooldown clearing, deletion, logout and key disconnection. The JSON CLI is used by host scripts
- `claude_features.py`: one-time `claude --help` detection of `--system-prompt-snapshot`
- `_log_redact.py`: command/env-assignment redaction helpers
- `stream_events.py`: normalized stream events + Claude stream parser
- `codex_events.py`: Codex JSONL parser
- `gemini_events.py`: Gemini NDJSON + JSON parser
- `coalescer.py`: streaming text coalescing buffer used by bot streaming dispatch
- `gemini_utils.py`: Gemini CLI discovery, trusted folder, model discovery helpers
- `codex_discovery.py`: Codex model discovery via `codex app-server` JSON-RPC
- `process_registry.py`: subprocess tracking/abort/kill
- `auth.py`: provider auth detection
- `param_resolver.py`: task override resolution for cron/webhook one-shot runs
- `codex_cache.py`, `codex_cache_observer.py`: Codex model cache + observer
- `gemini_cache.py`, `gemini_cache_observer.py`: Gemini model cache + observer
- `grok_cache.py`, `grok_cache_observer.py`, `grok_discovery.py`: Grok model cache, observer and discovery

## Execution path

1. Orchestrator builds `AgentRequest`.
2. `CLIService._make_cli()` resolves model/provider.
3. `CLIServiceConfig` injects provider-specific global CLI args.
4. `create_cli()` selects provider wrapper.
5. provider executes subprocess and returns `CLIResponse`.
6. service converts to `AgentResponse`.

AI-bound user and selected bus inputs carry receipt/wait metadata in
AgentRequest.received_context or queue_context, separately from prompt.
CLIService sends cli_prompt in non-streaming, streaming and fallback calls;
display/state/log previews retain prompt. A queued-user block includes its own
receipt and takes precedence over a separate receipt line. Neither field
changes the system prompt. See [receipt context](messenger.md#ai-input-receipt-context)
for formats, timestamp sources and exclusions. Lock-wait metadata is frozen on acquisition,
so later preparation does not increase it. Agent tools additionally print response receipt
metadata as a separate first line of stdout for success or stderr for failure, before the
unchanged answer/Error body. Server replies use the calling agent's current timezone;
legacy/network replies use UTC. The API keeps received_at/received_context out of text/error.
These tool return lines are AI input and are not posted as user chat messages; the synchronous-question refusal
exit 1 and server-side no-invocation/no-session behavior are unchanged.

Environment variables injected into CLI subprocesses:

- `DUCTOR_CHAT_ID`
- `DUCTOR_TOPIC_ID` (when set)
- `DUCTOR_TRANSPORT` (active transport identifier, e.g. `"tg"`, `"mx"`)
- `DUCTOR_AGENT_NAME`
- `DUCTOR_INTERAGENT_PORT`
- `DUCTOR_HOME`
- `DUCTOR_SHARED_MEMORY_PATH`
- `DUCTOR_TRANSCRIBE_COMMAND` / `DUCTOR_VIDEO_TRANSCRIBE_COMMAND` when external transcription hooks are configured

Provider CLI subprocesses also receive `DUCTOR_AGENT_ROLE` (`main`
or `sub`). They execute in the bot container. Framework identity/routing
values override inherited, home-dotenv and provider-specific extras.
`DUCTOR_ORIGIN_CHAT_ID`, `DUCTOR_ORIGIN_TOPIC_ID`, `DUCTOR_ORIGIN_TRANSPORT`
retain the requesting chat/topic for IA turns; `DUCTOR_IA_TURN=1` marks such a
turn. Unset optional route fields are removed from the child environment.

## Main-chat CLI parameters

Configured globally in `config.json`:

- `cli_parameters.claude`
- `cli_parameters.codex`
- `cli_parameters.gemini`
- `cli_parameters.grok`

`CLIService` forwards them per provider.

## Task execution resolution (`param_resolver.py`)

Used by cron and webhook `cron_task` runs.

- input: `TaskOverrides(provider, model, reasoning_effort, cli_parameters)`
- output: immutable `TaskExecutionConfig`
- supported one-shot providers: `claude`, `codex`, `gemini`, `grok`
- validation:
  - Claude model in `CLAUDE_MODELS`
  - Codex model validated against `CodexModelCache`
  - Gemini aliases are accepted; other IDs must match the discovered registry when populated, or `gemini-*` / `auto-gemini-*` patterns when it is empty
  - Grok model validated against known IDs or the `grok-*` prefix
- Claude and Grok effort use their static support lists; Codex effort is validated against model-cache support; Gemini drops effort. Unsupported explicit overrides for Claude/Grok or cached Codex models raise `DuctorError`.
- task `cli_parameters` are appended after the global provider-specific args

## Streaming model

Normalized events in `stream_events.py` include:

- `AssistantTextDelta`
- `ToolUseEvent`
- `ToolResultEvent`
- `ThinkingEvent`
- `SystemStatusEvent`
- `CompactBoundaryEvent`
- `SystemInitEvent`
- `ResultEvent`

`ToolUseEvent.kind` is optional and can be `shell`, `file`, `search` or `web`.
Claude sets it for known built-ins, covering Bash, Read, Write, Edit,
NotebookEdit, Grep, Glob, WebFetch and WebSearch. Codex sets it for
`command_execution`, `file_change` and `web_search` and captures a string
`query` on web search items. A Codex file change with only a list of changes
has no file detail. MCP, Gemini, Grok and unclassified tools leave `kind` unset.

`CLIService.execute_streaming()` behavior:

- routes deltas/events to callbacks,
- forwards `CompactBoundaryEvent` through `on_compact_boundary` so the orchestrator can trigger silent memory-flush follow-up work,
- checks chat-wide and topic-specific abort markers on each event,
- if stream fails or lacks final result event:
  - aborted -> empty result,
  - non-error with accumulated text -> use accumulated text,
  - else retry non-streaming and mark `stream_fallback=True`.

Timeout behavior in current production paths:

- provider wrappers accept both `timeout_seconds` and `timeout_controller`, and pass both into executor helpers.
- `SubprocessSpec.timeout_controller` is used when orchestrator flows build a controller (`flows._make_timeout_controller`), including foreground, foreground named-session/follow-up and heartbeat execution.
- when no controller is supplied, executor falls back to plain `asyncio.timeout(...)`.
- if the executor's stream time limit alone cancels an event callback, `CLIService` waits for stream cleanup and returns a timeout result with the initial CLI session ID when available. Activity-based extensions do not apply during that callback. Gemini streaming retains its existing timeout behavior.
- timeout-only paths include cron/webhook one-shot runs, background `/session` workers and inter-agent turns. Task-result/task-question/session-injection turns also use timeout-only execution.

Status-callback nuance:

- `TimeoutController` warning/extension callbacks are not currently wired to emit `SystemStatusEvent`s, so UI labels like `timeout_warning`/`timeout_extended` depend on future callback wiring.

`messenger/telegram/message_dispatch.py` wraps delta delivery with `StreamCoalescer` (`coalescer.py`) so Telegram edits flush at readable boundaries (paragraph/sentence/idle/full flush).

Session recovery is orchestrator-managed (`flows._recover_session`), not CLIService-managed.

Recovery triggers handled in orchestrator flows:

- SIGKILL termination (`returncode == -SIGKILL`)
- invalid resumed session (`"invalid session"` / `"session not found"` from provider CLI)

The response models and final stream events carry optional `exit_after_answer` metadata when a CLI reports a final answer without an error flag but the process exits with a positive integer code. It contains the exit code and the untruncated answer, which may be empty. It is absent for exit code zero, signal termination, timeouts, stale-process cleanup, error-marked results, or output without a final answer. Background tasks use this metadata for failure classification. Normal chat, foreground named sessions, the heartbeat and inter-agent requests read it as described in orchestrator.md, and background named sessions as described in background.md; session injection does not yet.

Claude emits a `system` event with subtype `model_refusal_fallback` when a refusal makes it retry the turn on another model. The response models and the final stream event carry its two model ids as optional `model_fallback` (the last event of the turn wins, and each account-slot attempt is tracked on its own). An event without both ids as non-empty strings is ignored. Normal chat, foreground named sessions and heartbeat alerts show a notice for it; background tasks, cron, delegations and background named sessions do not.

## Provider specifics

### Claude

- non-streaming uses `--output-format json`; for a JSON result the parser uses the JSON `is_error` flag and passes the exit code through as `returncode`. Inter-agent Named-session runs and delegation questions answered in the original session report a nonzero integer exit code without an error flag as failure. Other consumers and streaming retain their existing failure classification; some still do not report failure based on the exit code alone.
- streaming uses `--output-format stream-json`
- respects `--max-turns`, `--max-budget-usd`, `--effort`, session resume/continue
- configured `claude_accounts` enable rate-limit rotation with bot-home cooldowns shared across project and title calls; account order and user timezone changes apply on reload. A rejection reported as a five-hour or weekly limit cools the entire slot. Other reported limit types cool only the requested model. If the CLI reports no limit type, an active cooldown for that model is refreshed if present. Otherwise the cooldown applies to the entire slot
- when a stored session is resumed, `--allow-account-switch` is passed right before `--resume` if `claude --help` lists it, so a session started under another slot continues instead of failing. The CLI then sends the conversation so far under the account now in use (see the README note on organization accounts). The help output is read as raw bytes and cached per CLI path once the check succeeds; a failed or timed-out check omits the flag and is retried on the next resume. `--continue`, new sessions and a `--resume` given only in `cli_parameters` do not get the flag
- the main Telegram bot exposes `/accounts` for authenticated-slot status, ordering and cooldown clearing. It shows the scope, reason and reset time of each active cooldown, including whether the time is estimated. Clearing a slot removes both its slot-wide and model-specific cooldowns. `logout.sh claude --prefer SLOT`, `--priority A,B,...` and `--clear-cooldown SLOT|all` delegate to the same module through the running container; short names resolve to `claude-NAME` (`default` resolves to `claude`). Invalid slots or incomplete/duplicate priority lists leave files unchanged
- Claude login expiry/revocation also switches immediately to the next hot slot in streaming, non-streaming and one-shot calls. Diagnostics are based on Claude Code 2.1.326 auth error text (the installed CLI's embedded JavaScript); transient network/refresh failures and external API-key errors do not expire slots. Failed logins are stored separately from cooldowns in `_claude-slots.json`, with only the nanosecond mtimes of `credentials.json` and `.credentials.json` captured before each attempt, never credentials or error bodies. A change to either file makes the slot eligible again; clearing a cooldown does not clear login expiry. `/accounts` shows expired logins separately from missing credentials.
- If every slot is marked expired, the top-priority slot is still attempted once. Success clears that slot's expired status even when mtimes are unchanged; failure preserves the actual error and adds a re-login instruction. Rotation skips slots with a slot-wide cooldown or a cooldown for the requested model. If no slot is ready for that model because of cooldowns, the first non-expired slot is probed once.
- From the main Telegram bot's `/accounts` or the slot menu in WebChat **CLI login**, choose **Log out** for an OAuth slot, including the default slot, and confirm. The slot keeps its priority and is skipped during normal rotation until you log in again.
- Running turns on the default `claude` slot do not hold the slot-use lock and may end with an authentication error if you log out at the same time. Usage for the in-flight turn may be recorded again when it finishes.
- `/accounts` also shows a saved Claude usage line per OAuth slot, with capture and reset times
- `login.sh` without a provider logs into the Claude default slot, like `login.sh claude`. Provider-specific login retains its authentication-based exit status.
- `logout.sh claude --list` reads authentication, configured priority and remaining cooldowns on the host without requiring a container. It lists each model with an active model-specific cooldown and its remaining time below the slot. Priority changes reach main within seconds and sub-agents at their next start; cooldown clearing applies to all on the next call
- config and cooldown read-modify-write transactions lock companion files and reload the latest data before changing it. Login registration defaults to Y (empty input or non-TTY registers; n/no declines), merging newly authenticated slots into the latest list
- the system and append-system prompts are always written to private (0600) temporary files and passed as `--system-prompt-file` / `--append-system-prompt-file` (regardless of size); the user prompt is sent over stdin on every OS, with no `--` separator or prompt argument. None of these texts appear in the process list (`ps`), and the temp files are removed after each attempt, including slot-rotation retries and failures
- one-shot cron/webhook-style runs (`cron/execution.py`) follow the same rule: the Claude and Codex task prompts go over stdin (Codex via `-`) and the Grok prompt through a 0600 `--prompt-file`, so none of them appears in argv

### Claude API key slots

Use `/secret set ANTHROPIC_CREDIT_API_KEY` in the bot's private chat, then `./scripts/login.sh claude-api` on the host. The optional key-name argument chooses another stored key. Registration appends `claude-api`, or initializes `["claude", "claude-api"]` for an empty priority list. See the [setup and recovery procedure](../installation.md#claude-api-key-slot).

`slot_is_api_key` requires a regular, non-symlink `settings.json` with a nonempty top-level string `apiKeyHelper`. Its private helper uses `store_secrets` and sends the value only to Claude. `slot_is_authenticated` accepts this configuration, and auth scans use the settings file timestamp. The API slot keeps its own settings while sharing project sessions and other entries; both host and web sharing refresh default settings plus the existing helper.

API slots stay eligible across OAuth expiry diagnostics: recording expiry is a no-op and stored expiry records are ignored, including streaming, all-cooling probes and one-shot tasks. `Credit balance is too low` on a failed subprocess follows rate-limit rotation with a one-hour estimated cooldown. If all slots are cooling down, the next request still attempts the first non-expired slot once.

`/accounts` labels connected API slots **API key** with priority and cooldown. `/usage` shows the same label in place of subscription windows. Host lists and web CLI login use localized labels. In Telegram `/accounts` or WebChat **CLI login**, choose **Disconnect key** for a connected API slot and confirm. This removes `apiKeyHelper` from its settings and saves the original command in `api-key-helper.detached`. The slot, helper script and stored key are retained. Web OAuth creation and re-login requests for both connected and disconnected API key slots return `api_key_slot`.

Use either of these methods to reconnect the key from the host.

- Put the value from `api-key-helper.detached` in the slot folder back into `apiKeyHelper` in that slot's `settings.json`. This also works for manually configured slots.
- If the slot is named `claude-api`, you can instead run `./scripts/login.sh claude-api` from the host checkout. Add the optional key-name argument if the slot uses a different stored key.

Host `--repair` preserves the helper, and logout `--disable`/`--remove` retains renamed settings plus the folder, helper and stored key for recovery.

Plaintext registration verifies names with `secret_keys`, reading no values. Encrypted registration detects the existing encrypted file and warns before skipping name verification; calls fail if the key is missing or the store is locked. An inherited `ANTHROPIC_API_KEY` in the bot's `.env` makes every slot use API billing. Credits apply only to the Console organization connected to that API key.

### Account usage

Telegram `/usage` is read-only and available on main and sub-agent bots under their existing allowlists. Claude usage is the last `rate_limit_event` received during normal CLI runs, including streaming, non-streaming and cron, webhook and background one-shot calls; it is not actively queried by this command. `cli/claude_usage.py` merges slot snapshots in `_claude-usage.json` beside the shared cooldown file, with a companion lock and atomic private writes. Buffered non-streaming and one-shot events use the process start time; streaming events use their line arrival time. Window values and slot status retain the newest capture time when runs finish out of order. A newer event with `unifiedWindows` removes any older stored five-hour or seven-day window missing from that event. A reported Fable window stays saved until replaced by a newer Fable value and appears as `Fbl` in the usage text. When the Fable value was captured before the slot's latest capture and the displayed times differ, both `/usage` and `/accounts` show the Fable capture time too. A listed window whose value cannot be read, a non-object `unifiedWindows` and events without that key only merge. An older event recorded late can restore a removed window. Missing values are shown as unavailable, with capture times on stored values. Deleting a slot, logging out of it or disconnecting its API key clears that slot’s saved usage record.

Codex uses `cli/codex_usage.py` to query `codex app-server` through the current `CODEX_HOME` login. Each command or refresh reads account limits with a 15-second deadline, sharing an in-flight query, reusing completed results for ten seconds, and terminating its launcher and descendant server processes afterward. A background refresh also runs when a Codex turn ends or a Codex one-shot run (cron, webhook or background) finishes; it shares an in-flight query but does not reuse completed results, and logs a repeated failure reason at WARNING only once. If the rate-limits endpoint requires ChatGPT authentication, these background refreshes pause until the modification time of `auth.json` changes or the file appears. Explicit usage requests, including the web chat usage refresh button, still follow the normal query and cache rules. The response uses the non-null primary and secondary windows. The last successful result is kept in process memory for the web chat header and is not written to disk; account identifiers are not stored. Missing login, timeouts and malformed responses are displayed separately.

The fixed-width view shows ten-cell bars and server percentages, including values above 100%. Reset times use `user_timezone`; a passed reset is labeled as reset rather than displayed as a new server value. A Codex window without a reset time omits that time. `/accounts` remains main-only and adds the same saved Claude values without bars.

### Claude transcript retention

The standard image installs `/etc/claude-code/managed-settings.d/10-dt-agent-retention.json` with `cleanupPeriodDays: 36500`, covering every in-container Claude invocation regardless of slot (bot calls, streaming, one-shot tasks, sub-agents, login and direct execution). Higher-priority managed sources such as organization server policies may supersede this local policy; administrators can deliberately override the value with a later-named drop-in in the same directory ([how Claude Code combines managed sources](https://code.claude.com/docs/en/managed-settings#how-claude-code-combines-managed-sources)).

Optional `ductor chat-log import` reads Claude and Codex transcripts into the
separate conversation history store; it does not alter provider transcripts.
History retention does not change this Claude CLI policy. See
[import and retention](chat_log.md).

### Claude auto memory

A new install created by onboarding also starts with Claude Code auto memory off: onboarding writes `DUCTOR_CLAUDE_AUTO_MEMORY="off"` to the repository root `.env` (not the `.env` in `DUCTOR_HOME`), and the image build then installs `/etc/claude-code/managed-settings.d/20-dt-agent-auto-memory.json` with `autoMemoryEnabled: false`. An install that predates this, or an image built without onboarding, has no such line, so updating changes nothing; to turn auto memory off there, add `DUCTOR_CLAUDE_AUTO_MEMORY=off` to the root `.env` and update (rebuild). With `off`, slot and project settings cannot turn auto memory back on. Removing the line and rebuilding only lifts the policy: it does not turn auto memory on, and a `false` already stored in a slot's settings still applies. Higher-priority managed sources may supersede this policy as well.

### Claude system prompt snapshot

Claude Code records its system prompt at session start and at compaction (`--system-prompt-snapshot`, default **on**), so a resumed turn keeps the old text even when `MAINMEMORY.md`, `PERSONA.md` or `BEHAVIOR.md` changed. DT Agent therefore runs Claude turns with `--system-prompt-snapshot off`, which renders the system prompt anew on every request, and assembles the appended parts on every turn:

- **Setting:** `claude_system_prompt_snapshot` (`"off"` default, `"on"`; restart-required; subs inherit and may override, see [config](../config.md#agentconfig-ductor_botconfigpy)). `"on"` omits the flag and goes back to the old policy (MAINMEMORY and roster on new sessions only), without a product rollback.
- **Which turns:** decided on the **effective provider** of the request (a request override wins over the configured one, `CLIService.resolve_provider`), only when it is Claude. The flag is added in `CLIService._make_cli` through the provider parameters (a user-given `--system-prompt-snapshot` parameter is not doubled). Foreground and result-injection turns also assemble MAINMEMORY + agent roster + the `append_system_prompt_files` blocks every turn; named sessions keep their policy (file blocks only) and share the assembling helper; inter-agent turns only get the flag; background tasks attach the creating agent's MAINMEMORY before the file blocks on new sessions for every provider and on resumed Claude sessions with snapshot refresh active, without the roster (only registered agent paths supply MAINMEMORY); cron/webhook one-shot runs and topic title generation are unchanged.
- **Detection:** the first Claude turn runs `claude --help` once per process (no model call, 5 s limit) and caches whether the flag is listed. If the CLI lacks the flag, or the probe fails (missing binary, non-zero exit, timeout), the flag is omitted, one warning is logged, and the assembling falls back to the old new-session policy so that nothing is dropped.
- **Other providers are unchanged:** Codex receives the context after the user prompt, Gemini through its system temporary file, Grok through `--rules`; none of them gets the flag. No prompt text appears in the process list (files/stdin as before), except Grok's `--rules` value, which the Grok CLI accepts only as an argument.
- **Cost:** with the flag off the request is rendered every time; an unchanged text keeps the prompt-cache hit, and only the first request after the text changed pays one cache rewrite. Real usage figures are not asserted here.

### Codex

- fresh runs use `codex exec --json --color never --skip-git-repo-check`
- streaming and batch parsing ignore exactly repeated completed agent-message text within each turn, resetting the comparison at turn starts and at the start of tool items the parser recognizes
- resumed runs use `codex exec resume [--json] -- <session_id>` and do not go through the same `--color never --skip-git-repo-check` path
- sandbox/approval flag selection from `permission_mode`
- reasoning effort via `-c model_reasoning_effort=...`
- `continue_session=True` is ignored for Codex

### Gemini

- command via `gemini` (or `node <index.js>` when resolved)
- non-streaming `--output-format json`, streaming `--output-format stream-json`
- permission bypass maps to `--approval-mode yolo`
- always includes `--include-directories .`
- trusts workspace path in `~/.gemini/trustedFolders.json`
- may inject `GEMINI_API_KEY` from the DT Agent config when Gemini settings indicate API-key mode and no env key is set

### Grok

- `grok --output-format json` or `stream-json`, with model and permission options
- bypass uses `--always-approve`; effort uses `--reasoning-effort`
- supports `--resume` and `--continue`; the user prompt always goes through a private (0600) temporary `--prompt-file`, never argv, so it is not visible in the process list. `--system-prompt-override` and `--rules` have no file form in the Grok CLI and still travel as argv values

Foreground user conversations recheck the **resolved session provider** authentication immediately before CLI execution. Text, media and prompt-button turns, including named-session foreground follow-ups, return localized host-repository `./scripts/login.sh <provider>` instructions and do not run the CLI when unauthenticated. Authentication changes are reread on the next user turn; Gemini can use its configured API key. Telegram, Matrix, Slack and direct API use these shared orchestrator flows. Inter-agent, cron and webhook task execution paths are unchanged by this foreground check.

## Auth detection (`auth.py`)

Statuses: `AUTHENTICATED`, `INSTALLED`, `NOT_FOUND`.

- Claude: `~/.claude/.credentials.json`
- Claude first scans other `claude`/`claude-*` slots under `$DUCTOR_HOME/.cli-auth/` for `.credentials.json`, `credentials.json`, or a slot-local `apiKeyHelper` in regular `settings.json`; fallback paths then use `ANTHROPIC_API_KEY`, then `claude auth status`
- Codex: `$CODEX_HOME/auth.json`
- Codex fallback paths: `OPENAI_API_KEY`; install markers: `version.json` or `config.toml`
- Gemini:
  - CLI presence (`find_gemini_cli`)
  - OAuth creds (`~/.gemini/oauth_creds.json`)
  - env/.env/API-key/Vertex markers
  - `settings.json` selected auth mode
  - optional fallback to `~/.ductor/config/config.json` `gemini_api_key`
- after changing a Gemini key in the host home `.env`, run `docker compose up -d` to recreate the container before retrying login

- Grok: `$GROK_HOME/auth.json` (default `~/.grok`), then `XAI_API_KEY`, then authenticated `grok models`; binary/config markers indicate installation

## Model caches

### Codex cache

- file: `~/.ductor/config/codex_models.json`
- discovery source: `discover_codex_models()` (`codex_discovery.py`) via `codex app-server` (`initialize` + `model/list`)
- loaded on startup with force refresh
- hourly refresh loop

### Gemini cache

- file: `~/.ductor/config/gemini_models.json`
- startup forces discovery; hourly checks can reuse a fresh cache (24-hour age threshold)
- refresh callback updates runtime Gemini model registry (`set_gemini_models`)

### Grok cache

- file: `~/.ductor/config/grok_models.json`
- discovery source: `grok_discovery.py`
- startup forces discovery; hourly checks reuse fresh cache when possible
- refresh callback updates the runtime Grok model registry

Caches are started only for installed providers. Static Claude IDs remain
available to directives/API metadata.

## Process registry

`ProcessRegistry` provides:

- registration/unregistration by chat with optional `topic_id` tracking
- `has_active(chat_id, topic_id=None)`: when `topic_id` is given, only processes for that specific topic are considered active; otherwise any process for the chat qualifies
- abort markers (`was_aborted`, `clear_abort`)
- `kill_all(chat_id)`
- `kill_for_task(task_id)` for background-task cancellation
- stale wall-clock cleanup (`kill_stale(max_age_seconds)`, run by the heartbeat with `cli_timeout * 2`)
  - a process registers the longest its request lets it run (`limit_seconds`: the request timeout, or a timeout controller's timeout plus all its extensions)
  - labels `task:`, `ns:`, `interagent:` and `cron:` that registered a limit are stale after twice that limit; every other label (the foreground turn `main`, `dm-topic-title`, memory jobs) and a limit-less one use the default age
  - Gemini registers its own process and passes the same limit; whatever provider ran the call, `ProcessRegistry` remembers the (chat, label) of a stale kill and `CLIService.execute` / `execute_streaming` set `AgentResponse.stale_killed` from it (cleared when a run of that label starts)
  - the process is marked `stale_killed` before it is killed; the executor copies the mark to `CLIResponse.stale_killed` (or to the final `ResultEvent` when streaming), `CLIService` copies it to `AgentResponse.stale_killed`, and `TaskHub` reports the task as `failed`; inter-agent Named executions and delegation questions answered in the original session also report failure

`TaskHub` uses `kill_for_task(task_id)` before cancelling the asyncio task so streaming subprocess pipes unblock cleanly.

Windows uses process-tree termination (`taskkill /F /T`) to avoid orphaned child processes.
