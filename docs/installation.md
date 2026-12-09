# Installation

A new host needs Git, Bash, Python 3.9+ for onboarding, Docker Engine, and the Docker Compose plugin
v2 or newer. The account running these commands must be able to use Docker.
The bot home on the host is mounted at `/ductor` in the bot container.
The image user is built with the onboarding account's UID/GID (`DUCTOR_UID` and
`DUCTOR_GID`, each defaulting to 1000); ensure that account can read/write the home.
Every onboarding option is listed in [Onboarding options](#onboarding-options) below. Host scripts such as `scripts/onboard.sh` are run by the operator on the host; an agent in the container asks the operator to run them.

## Start a new installation

1. Clone the repository and switch to the latest release:

   ```bash
   git clone https://github.com/ryuhaneul/dt-agent.git ductor
   cd ductor
   git checkout "$(git tag --list 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1)"
   ```

   The last command checks out the highest vX.Y.Z release tag (detached HEAD), the same
   release `scripts/update.sh` selects by default. A plain clone stays on the head of
   `main`, which can be ahead of the latest release.

2. Run onboarding. It asks for a Telegram bot token, allowed user IDs, and
   timezone and bot UI language, then writes the host home and Compose environment files. Secret input is trimmed; Telegram tokens must match ASCII digits:letters/digits/underscore/hyphen, with a nonempty suffix and no internal whitespace. Invalid tokens stop onboarding without displaying their value:

   ```bash
   ./scripts/onboard.sh
   ```

   For an unattended setup, put the bot token in a file and provide the
   required values without exposing the token as a command argument:

   ```bash
   ./scripts/onboard.sh --no-prompt --telegram-token-file /path/to/token-file --allowed-users 123456789
   ```

   Use `--home DIR` to choose another host home. Login/logout/update automatically read the repository-root `.env` DUCTOR_HOME key; no export is needed. Nonempty environment DUCTOR_HOME overrides that saved key, then the fallback is ~/.ductor. For the home, only that key is parsed, with quotes handled; `update.sh` also reads `COMPOSE_PROFILES`. The env file is never sourced. Timezone precedence is `--tz` → `ONBOARD_TZ` → saved `user_timezone` on reruns → detected host timezone → `UTC`; system detection tries a ZoneInfo-valid `TZ`, `/etc/timezone`, then the `/etc/localtime` symlink path after `zoneinfo/`. The interactive question displays the selected default. Language precedence is `--language` → `ONBOARD_LANGUAGE` → saved `language` on reruns → supported host locale → `en`. First installation starts from the example; reruns use saved config as the basis and add missing defaults recursively. `--api` and `--webhook`
   enable those listeners; `--bind ADDR` chooses their host bind address
   (default `127.0.0.1`). Onboarding publishes ports only for enabled
   **main-agent** listeners in the ignored `compose.override.yml`.
   Sub-agent webhooks remain inside the container. Re-running onboarding
   preserves existing files unless `--force` is given. To change a listener
   port, edit the saved main `config/config.json` and rerun onboarding
   without `--force`; this refreshes `compose.override.yml` from the saved
   settings. With --force, onboarding uses the saved config as its basis and updates
   only supplied options/environment values or interactive answers. It preserves
   groups, heartbeat settings, listener ports, credentials and custom keys, and
   recursively adds only missing example defaults. Enter keeps saved question
   defaults; the saved Telegram token stays hidden and blank input retains it.
   Groups change only with --allowed-groups/ONBOARD_ALLOWED_GROUPS, not a question.
   Env-file force/replacement and permission rules are unchanged; back up first.
   One setting is carried over: a --force rerun keeps `DUCTOR_CLAUDE_AUTO_MEMORY` in the
   repository root `.env` as written, or keeps it absent. A root `.env` that cannot be
   read, or that Compose would reject, is replaced without it. A value that refers to
   another variable is kept as written, but that other variable is not carried over.
   To reset configuration, delete DUCTOR_HOME/config/config.json and rerun onboarding.

3. Build and start:

   ```bash
   docker compose up -d --build
   docker compose logs --tail=100 ductor-bot
   ```

   Keep one bot container per `DUCTOR_HOME`. Sharing a home between bot
   containers is unsupported.

4. Check for `Bot online` in the logs, then authenticate the provider selected in saved config (default Claude), and check status. This matches the onboarding completion notice:

   ```bash
   ./scripts/login.sh claude
   ./scripts/status.sh
   ```

   Use codex/gemini/grok instead if that is the provider in your config. Use only the providers you need. CLI auth persists in the mounted
   `.cli-auth` directory. Gemini can also use a configured API key.
   If emergency web chat is enabled, its account menu also offers [CLI login](modules/webchat.md#cli-provider-login) for Claude, Codex and Grok, including Claude slot creation.

Onboarding language precedence is `--language` → `ONBOARD_LANGUAGE` → saved language on reruns → the first nonempty server locale (`LC_ALL`, `LC_MESSAGES`, `LANG`) → `en`. It extracts the language part, for example `ko_KR.UTF-8` → `ko`; an unsupported server locale falls back to `en`. Supported bundled codes are `de`, `en`, `es`, `fr`, `id`, `ko`, `nl`, `pt`, `ru`. Unsupported explicit options/environment/question answers fail before writes. Question 5 displays the saved or detected default; Enter retains it; the decided language also sets the onboarding questions, errors, completion notice and the `onboard.sh` preflight messages (commands, options, codes and paths stay untranslated); `login.sh`, `logout.sh`, `status.sh`, `update.sh` and `rebuild.sh` use the same order without `--language` (`ONBOARD_LANGUAGE`, the language saved in the host home's config, the server locale, `en`) as well as command-line errors and the `--help` text, and answering question 5 changes the texts that follow. `config.language` controls bot UI messages. Existing config is retained without `--force`, and the language line of the completion notice reports the saved value. Option names are read in full: an abbreviation such as `--lang=ko` is an unknown-argument error in the decided language (exit 2, nothing written).

## Claude API key slot

1. In a private chat with the bot, use `/secret set ANTHROPIC_CREDIT_API_KEY` to store the API key.
2. From the host repository, run:

   ```bash
   ./scripts/login.sh claude-api ANTHROPIC_CREDIT_API_KEY
   ./scripts/logout.sh claude --list
   ./scripts/status.sh
   ```

   The key-name argument defaults to `ANTHROPIC_CREDIT_API_KEY`. Names must match `^[A-Z_][A-Z0-9_]*$`. An existing OAuth credential file in `claude-api` must first be retired with `./scripts/logout.sh claude --remove claude-api`.
3. The script creates `.cli-auth/claude-api/api-key-helper.sh` (0700) and a regular `settings.json` (0644), sharing sessions and other settings with the default slot. It appends `claude-api` without changing existing priority; an empty list becomes `["claude", "claude-api"]`. Re-running it replaces the selected key name and refreshes settings.

The helper reads only the selected stored key when Claude runs. The plaintext registration check reads key names only; a missing key exits with a `/secret set` instruction and leaves priority unchanged. For an encrypted store, registration prints a warning and skips key-name verification because the host login subprocess lacks the bot's process-owned RPC credentials. Calls through that slot fail if the key is missing or the store is locked; unlock it through the bot before use.

`/accounts`, `/usage` and host slot lists show **API key**; `status.sh` includes its stored key name. The web CLI login dialog shows the API key badge and directs API slot management to the host script. Credit exhaustion records a one-hour cooldown and rotates to the next available slot. If all slots are cooling down, the next request still tries the first non-expired slot once.

Run `./scripts/login.sh claude --repair` to refresh shared settings while retaining the API helper and keeping the default slot file unchanged. Both `./scripts/logout.sh claude --disable claude-api` and `--remove claude-api` remove the slot from priority and rename its settings to `settings.json.removed-<timestamp>`. The folder, helper and stored key remain available; the command prints `./scripts/login.sh claude-api ANTHROPIC_CREDIT_API_KEY` for recovery when its standard helper header is present.

**Billing:** keep `ANTHROPIC_API_KEY` out of the bot's `.env` when using subscription slots alongside this slot. An inherited value makes all slots use API billing. Credits apply only to the Console organization connected to the API key.

## Onboarding options

`scripts/onboard.sh` (a wrapper that checks Python, Docker and Compose before calling `scripts/onboard.py`) accepts the options below. Run `./scripts/onboard.sh --help` for the parser-only help. Precedence is explicit argument → environment variable → default or interactive question.

| Option | Environment | Behavior |
|---|---|---|
| `-h`, `--help` | | Show argparse help. |
| `--no-prompt` | | Disable TTY questions; the Telegram token file and allowed users are still required; saved values can be reused on reruns. |
| `--home PATH` | `DUCTOR_HOME` | Host persistent home; expands `~` and resolves to an absolute path. |
| `--telegram-token-file FILE` | `ONBOARD_TELEGRAM_TOKEN_FILE` | Read and trim one nonempty line; validated like the hidden interactive input. Never pass a token literal as an option. |
| `--allowed-users IDS` | `ONBOARD_ALLOWED_USERS` | Comma-separated numeric Telegram user IDs; required. |
| `--allowed-groups IDS` | `ONBOARD_ALLOWED_GROUPS` | Comma-separated numeric group IDs; optional. Use `=` for negative IDs. An explicit empty value clears saved groups. |
| `--tz ZONE` | `ONBOARD_TZ` | IANA timezone; on reruns the saved value, then the detected host timezone, then `UTC`. |
| `--language CODE` | `ONBOARD_LANGUAGE` | Bot UI language; must be a bundled code (`de`, `en`, `es`, `fr`, `id`, `ko`, `nl`, `pt`, `ru`). Saved value on reruns, then the server locale, then `en`. |
| `--transport none\|matrix\|slack` | `ONBOARD_TRANSPORTS` (comma-separated) | Repeatable extra transports; Telegram is kept. `none` cannot be combined with another value. |
| `--matrix-homeserver URL` | `ONBOARD_MATRIX_HOMESERVER` | Required when adding Matrix. |
| `--matrix-user-id ID` | `ONBOARD_MATRIX_USER_ID` | Required when adding Matrix. |
| `--matrix-password-file FILE` | `ONBOARD_MATRIX_PASSWORD_FILE` | Without a saved Matrix password or access token, exactly one of the password file or access-token file is required (both together are rejected); a rerun can reuse the saved credential and omit both. Credentials stay in the private config. |
| `--matrix-access-token-file FILE` | `ONBOARD_MATRIX_ACCESS_TOKEN_FILE` | Same condition as the password file above; giving one replaces the saved credential of the other kind. |
| `--matrix-device-id ID` | `ONBOARD_MATRIX_DEVICE_ID` | Required together with a Matrix access token. |
| `--matrix-allowed-rooms IDS` | `ONBOARD_MATRIX_ALLOWED_ROOMS` | Comma-separated room IDs; at least one Matrix allowlist (rooms or users) must be nonempty. |
| `--matrix-allowed-users IDS` | `ONBOARD_MATRIX_ALLOWED_USERS` | Comma-separated Matrix user IDs; see the rooms option. |
| `--slack-bot-token-file FILE` | `ONBOARD_SLACK_BOT_TOKEN_FILE` | Required when adding Slack unless a bot token is already saved; a rerun can reuse the saved token and omit the file. |
| `--slack-app-token-file FILE` | `ONBOARD_SLACK_APP_TOKEN_FILE` | Required when adding Slack unless an app token is already saved; a rerun can reuse the saved token and omit the file. |
| `--slack-allowed-users IDS` | `ONBOARD_SLACK_ALLOWED_USERS` | Comma-separated; at least one Slack allowlist (users or channels) is required. |
| `--slack-allowed-channels IDS` | `ONBOARD_SLACK_ALLOWED_CHANNELS` | Comma-separated; see the users option. |
| `--api` / `--no-api` | `ONBOARD_API` | Enable or disable the WebSocket API listener (default disabled); enabling it also adds the `api` build extra. |
| `--webhook` / `--no-webhook` | `ONBOARD_WEBHOOK` | Enable or disable the webhook listener (default disabled). |
| `--bind IP` | `ONBOARD_BIND` | Numeric bind IP for the published API and webhook ports; default `127.0.0.1`. |
| `--force` | | Allow file updates; config keeps values you did not supply and gains missing defaults, env files can still be replaced. Back up first. |

Boolean environment values accept `true`/`false`, `yes`/`no`, `1`/`0`, `y`/`n`. The removed `--ssh`/`--no-ssh`/`ONBOARD_SSH` inputs fail with a nonzero exit (the image includes `ssh` and `scp` by default).

## Configuration

The host config is `<resolved host home>/config/config.json`; login/logout/update resolve that home from nonempty environment DUCTOR_HOME, repository `.env`, then `~/.ductor`. Inside
the container, `AgentConfig.ductor_home` defaults to `/ductor`.
The example config sets `ductor_home` to `/ductor`. Keep this container path
in the generated `config.json`.

The optional direct WebSocket API uses the `api` block in `config.json`.
Set `api.enabled` there after adding PyNaCl to the image. If its token is
empty, the runtime generates and persists one at API startup. The default
image does not include the API extra. See [API](modules/api.md) for the
protocol and [configuration](config.md) for fields.

Onboarding writes repository `.env` (Compose inputs), home `.env` (optional
provider keys), home `.env.shared` (browser token/timezone), home `secrets.env` (an empty
store for tool credentials, created only when missing), and
`config/config.json`; generated files use mode `0600` and `.cli-auth` uses `0700`.
Enable image extras through onboarding (`--transport matrix`, `--transport slack`,
`--api`, as needed). Matrix/Slack are additional transports during
onboarding; Telegram credentials are still required. See [Matrix setup](matrix-setup.md).

The bot image always installs openssh-client (`ssh`, `scp`). `ssh` is no longer
a Python extra; `DUCTOR_EXTRAS=ssh` fails the build. Onboarding `--ssh`,
`--no-ssh`, or a present `ONBOARD_SSH` fail nonzero with
`ssh extra was removed; openssh-client is included in the image by default`. PyNaCl remains optional through `api`.
Sources: [Dockerfile](../docker/ductor-bot/Dockerfile),
[onboarding](../scripts/onboard.py).

Runtime restart-required config changes need a bot restart. Compose environment
changes need `docker compose up -d` to recreate affected services; a simple
container restart retains the old environment. Runtime home `.env` edits take
effect at the next CLI invocation only for keys not already present in the
container environment. See [environment precedence](config.md#external-api-secrets-and-environment).

## Operation

```bash
docker compose logs -f ductor-bot
docker compose ps
./scripts/status.sh
docker compose up -d --build
docker compose down
```

`docker compose down` stops the stack. The mounted `DUCTOR_HOME` directory
is retained. For a source update, inspect the upstream changes, then run
`./scripts/update.sh` or specify a release, for example `./scripts/update.sh v1.5.16`.
The optional argument must be a vX.Y.Z release tag; other arguments exit 2.
By default the script selects the highest vX.Y.Z tag fetched from origin.
After switching, the checkout is pinned to the release tag (detached HEAD), not
a branch; a checkout already at the release commit is left unchanged.
For non-release code, check out the branch or commit manually and use
`scripts/rebuild.sh`. Before using the old update script after downgrading to
a release that predates this behavior, run `git checkout main`. The script
that starts the update runs to completion; later steps may fail if the older
release lacks required files (e.g. the web chat gateway step). Only tags currently present on
origin count as releases; local-only tags are not used. If a tag on origin whose name starts with `v` now points to a different commit than the local tag of the same name, the update stops at the fetch; delete the local tag (`git tag -d <tag>`) and retry. If the target release would overwrite local files (including untracked or Git-ignored files), the update stops without changing the checkout; move or remove those files before retrying. Review the maintenance flows before using them
with active work. Rebuild/update recreate services and can interrupt running
work. Keep a reviewed ref and home backup for rollback. When `update.sh` built the image and the swap was declined, or the script stopped before the swap, run it again for the same release (`./scripts/update.sh vX.Y.Z`): it offers to swap to the image already built instead of building again, and then runs the same steps as after any swap. The offer appears only while the bot's image name still points to that build and the bot container runs another image; otherwise the script asks whether to rebuild, as before. The build is recorded in one file in the checkout's Git directory. Run one build or swap command at a time in a checkout (`update.sh`, `rebuild.sh`, `docker compose build` or `up`, `scripts/webchat.py up`). An update that is run by an older script, such as the first update to the release that introduces this, leaves no record. After a successful container swap, both scripts run
`docker builder prune -f --filter until=24h` to remove build cache that no build used in the last 24 hours.
The Docker build cache is shared by the host, so this can include cache from other projects; cache that Docker
still shares with an existing image is kept, and images are not removed. With the classic image store (the
`overlay2` storage driver: the default before Docker Engine 29.0, and kept by hosts upgraded from an earlier
release), the image that a build replaces stays on the host as an untagged image and keeps its layers, so the
cleanup does not free them.
To free that space, remove the untagged image yourself, for example with `docker image prune`, which removes
every untagged image that no container uses.
Cleanup failures are reported but do not make the update or rebuild fail.

After a successful container swap, `scripts/update.sh` runs
`python3 scripts/webchat.py up` when the repository's `.env` lists `webchat` in
`COMPOSE_PROFILES`. For the first upgrade with `update.sh` from a version that
predates this step, rerun `python3 scripts/webchat.py up` manually after upgrading.
The older script running that upgrade lacks the gateway refresh step. Also rerun
the command manually after upgrading without `update.sh`.

## Troubleshooting

- Telegram token whitespace/format error: onboarding trims leading/trailing whitespace and rejects internal whitespace or invalid format without echoing the token. Correct the private input file; existing saved config is kept without --force, so correct it privately or back up before rerunning with --force.
- Bot did not start: inspect `docker compose ps` and
  `docker compose logs ductor-bot`.
- Bot cannot answer: check transport credentials and allowlists in
  `config.json`, then run `./scripts/status.sh`. Actual allowlist denials are logged at INFO without content, at most once per retained chat/user pair per 10 minutes (bounded cache: up to 1,024 pairs). A missing provider login produces localized instructions before any user-turn CLI call; from the host repository run `./scripts/login.sh <provider>` and retry.
- Provider cannot run: authenticate that provider through
  `./scripts/login.sh <provider>` and inspect the bot logs.
- Unexpected `/start` language: check saved `config.language`. Use `--language`/`ONBOARD_LANGUAGE` with --force to update saved config; existing config is kept without `--force`.
- Telegram command buttons: known DT Agent slash commands use typed-command handlers/filters; unknown slash commands stay AI prompts.
- Sub question has separate context: see [delegation questions](modules/multiagent.md#questions-during-delegation) for the 60s async-delegation active-session wait and source-header fallback. Verified synchronous-delegation questions to main are rejected by the server; include questions in the final report.

- Webhooks cannot arrive: configure the webhook listener and publish or
  proxy the required port; the default Compose file does not publish it.

Sources: [onboarding options/output](../scripts/onboard.py),
[login](../scripts/login.sh), [Compose](../compose.yaml),
[image](../docker/ductor-bot/Dockerfile), [rebuild](../scripts/rebuild.sh),
[update](../scripts/update.sh).

## Conversation history and recovery queue (optional)

Merge this block into the main agent's `config/config.json`, keeping your existing
Telegram transport and access settings:

```json
{"chat_log": {"enabled": true}}
```

Restart the bot with `docker compose restart ductor-bot`, then check activation
and preview transcript import:

```bash
docker compose exec ductor-bot ductor chat-log status
docker compose exec ductor-bot ductor chat-log import --dry-run
docker compose exec ductor-bot ductor chat-log import
```

Recording defaults to `false` and works independently of the web UI. Enabling it
also buffers failed public bus deliveries during Telegram outages and sends them
in order after recovery. Long messages use progress-aware chunk splitting, which
can change their split positions. A chunk accepted by Telegram just before its
response is interrupted can be duplicated once. See [recording runtime](modules/chat_log.md)
for storage, imports, restart behavior and safe disabling.

## Web chat (optional)

Enable recording first, then merge a `webchat` block. Both activation flags default
to `false`; web startup requires `chat_log.enabled=true`. Main must use Telegram.
For direct TLS exposure:

```json
{
  "chat_log": {"enabled": true},
  "webchat": {
    "enabled": true,
    "exposure": "direct",
    "domain": "chat.example.com",
    "acme_email": "admin@example.com",
    "allowed_ips": ["203.0.113.0/24"]
  }
}
```

Optionally set `webchat.direct_bind_address` to a specific IPv4 address, such as a WireGuard interface address, to bind direct HTTP/HTTPS listeners there and disable their IPv6 listeners. Configure host firewall rules separately.

Replace the example domain, email and reserved client range with your own values.
Point DNS at the host and make HTTP/HTTPS ports available for the gateway and
ACME HTTP-01 validation. External exposure requires an explicit client IP allowlist.
For direct exposure, allow inbound TCP ports 80 and 443 in the host firewall for
certificate issuance and HTTPS access.
For `behind_proxy`, configure `trusted_proxies`, an internal IPv4 `bind_address`
and `allowed_ips` for client filtering (or enforce the client allowlist at the
trusted outer ingress). For example, use `127.0.0.1` when the outer proxy runs on the same host, with
`127.0.0.1/32` as the trusted proxy. For a remote proxy, choose an actual internal
interface address and its trusted proxy CIDR. Avoid a wildcard bind. Preserve the incoming
Host and forward the real client address from the trusted proxy.
The pinned NPMplus tag binds HTTP and HTTPS only to `bind_address` in this mode;
its release does not support `DISABLE_HTTPS`. Account for both listener ports
when choosing a bind address and port pair; forward outer HTTPS to its HTTP listener.

Set credentials, validate configuration, restart the bot and create the gateway:

```bash
docker compose exec -it ductor-bot ductor webchat set-password
docker compose exec ductor-bot ductor webchat check-config --json
docker compose restart ductor-bot
python3 scripts/webchat.py up
```

Use a password of at least 12 characters. Open the configured HTTPS origin from
an allowed client, log in and confirm a new authenticator QR code or an existing
Base32 seed. `check-config` returns error-code strings and exits 1 on validation
failure; see the [JSON contract](modules/webchat.md#bridge-contracts).
The enabled bot creates `webchat/share/bridge.token` when its bridge starts.
If `up` reports `bridge_token_missing`, restart the bot and wait for the bridge
to start before retrying; the helper exits before starting gateway services.

The host helper records `DTW_*` values and merges `webchat` into `COMPOSE_PROFILES`
in the repository-root `.env`. Run `python3 scripts/webchat.py up` again after
onboarding with `--force` rewrites that file. Gateway startup verifies the pinned
NPMplus template, configures CrowdSec AppSec and checks web health. Review
`python3 scripts/webchat.py status` and `docker compose --profile webchat ps`
when troubleshooting. Configuration changes require a bot restart and another
`up` for gateway settings.

To disable the web service, run `python3 scripts/webchat.py down`, set
`webchat.enabled=false` and restart the bot. Recording and its recovery queue
continue while `chat_log.enabled` remains true. Gateway volumes and web data
are preserved. `down --purge` deletes gateway volumes and gateway state; back up
before using it. File editing creates original-byte backups; coordinate shared
memory edits with external writers to avoid a race. See [web chat](modules/webchat.md)
for authentication maintenance, bridge errors and file recovery.
