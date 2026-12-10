# background/

Named background session execution for `/session`.

Scope: this module is only `/session` named-session execution. Delegated tasks are documented in `docs/modules/tasks.md`.

## Files

- `background/observer.py`: `BackgroundObserver` lifecycle, execution, cancellation, result callback
- `background/models.py`: `BackgroundSubmit`, `BackgroundTask`, `BackgroundResult`

## Purpose

Run named session work asynchronously without blocking chat flow.

Typical flow:

1. user sends `/session <prompt>`
2. named session is created in registry
3. background task runs via `BackgroundObserver`
4. result is wrapped and delivered through message bus
5. named session metadata is updated with returned session ID

## Execution model

`BackgroundObserver.submit(...)`:

- enforces per-chat cap (`MAX_TASKS_PER_CHAT = 5`)
- creates in-memory `BackgroundTask`
- starts async worker task
- auto-removes completed in-memory entries

Two execution paths:

- named session (`session_name` set): CLIService execution with resume support
- stateless one-shot (no session): shared one-shot runner (`infra/task_runner.py`)

Timeout source:

- observer is constructed with `config.timeouts.background`

## Status values

Common statuses:

- `ok` (named-session success)
- `success` (stateless success)
- `error:timeout`, `error:cli`, `error:internal`, `error:cli_not_found`
- `aborted`

A named-session run that reports an answer and then exits with a positive code (`exit_after_answer`, see cli.md) is delivered as `ok`, with the answer, a blank line, and the exit notice (`session.exit_after_answer`). If the answer is empty or whitespace-only, only the notice is delivered, except that an error-marked empty answer remains `error:cli`. The notice is included in the same message as the answer (foreground turns use a separate message).

## Wiring

- observer is created by `ObserverManager.init_task_observers(...)`
- result callback is wired in `ObserverManager.wire_to_bus(...)`
- delivery formatting/injection is handled by `MessageBus` + registered transport adapters (`TelegramTransport`, `MatrixTransport`)

## Limits and persistence

- in-memory running task map is not persisted
- named-session metadata persistence lives in `session/named.py` (`named_sessions.json`)
- primary Telegram and Matrix startup both plan recovery of eligible persisted `running` named sessions and may submit background follow-ups
- secondary transports sharing an orchestrator skip the primary recovery sequence
