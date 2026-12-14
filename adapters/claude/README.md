# `adapters/claude` — Claude Code adapter

A black-box adapter connecting the Claude Code CLI (`claude`) to AAIO. Sessions, models, and tools belong to Claude Code; the runtime only wakes the adapter, validates and stores contract events, delivers `outbox/`, and tracks instance state.

## Files

```text
adapters/claude/
  MANIFEST.toml   Declares instance copies, host dependency (`claude`), and config keys
  run.py          Entry script invoked by instance/runtime/run.py (<python> run.py <instance dir>)
  fake-claude.py  Test fake used by regression tests (no real model calls)
  README.md       This file
```

Only `run.py` is copied into each instance's `adapter/` directory. Identity files are shared across all adapters (`instance/runtime/IDENTITY.<role>.md`, copied to `IDENTITY.md` at the instance root by `recruit.py`). Instances have **no** `config.toml` of their own; `local/config` names the block to read from `<global dir>/config.toml`.

## Turn lifecycle

```text
instance/runtime/run.py decides to wake
  -> starts <python> <instance>/adapter/run.py <instance>
       run.py reads local/session (conversation ID) and the wake text from stdin ({"prompt": ...})
       run.py invokes: claude -p <wake text> --session-id/--resume ... --output-format stream-json
       claude runs the entire model -> tool -> model loop internally
       run.py translates stream-json line by line into contract events on stdout
  -> instance/runtime/run.py validates and writes events to local/events.db as they arrive, waits for result, delivers outbox/
```

Whether to pass `--session-id` or `--resume` is tracked in `local/claude.session` (two lines: the runtime conversation ID and the Claude session ID). When the runtime switches conversations (idle TTL or `ops.py fresh`), `local/session` changes and `run.py` starts a fresh Claude session.

**The session marker is written before `claude` starts**: otherwise a turn killed mid-startup (`ops.py stop`, timeout, or crash) would leave no record, and the next tick would reuse `--session-id` on an already-created session—causing Claude to fail with `already in use` and empty stdout on every subsequent tick. If `already in use` still occurs before any events are emitted, `run.py` falls back once to a brand-new session ID and retries.

Tools (`Bash`, `Read`, etc.) are executed by Claude Code itself; the runtime never executes tools or checks tool pairing.

## Global config block

`local/config` points to a block in `<global dir>/config.toml` (the template uses `[config3]`):

```toml
[config3]
adapter = "claude"
model = ""                              # empty = Claude Code's default model
permission_mode = "bypassPermissions"   # unattended runs must skip interactive prompts
config_dir = ""                         # empty = Claude Code's default config dir; set an alternate path to switch accounts
# turn_timeout_minutes = 60
```

See [`DEPLOY.md`](../../DEPLOY.md) for CLI installation and authentication notes.

## Overrides and environment

- **Replace the CLI command**: set `AAIO_TEST_CLAUDE_CMD` (used by `dev/tests/regress.py`, group `e`: `e1`–`e9`, with `fake-claude.py`).
- **Switch account / config directory**: set `config_dir` in the global config block (sets `CLAUDE_CONFIG_DIR` for the `claude` process).
- **Disable Claude auto-memory**: `run.py` sets `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` by default so durable memory stays in the instance's own `.aaio/` documents.
- **Diagnostics**: full `claude` stderr is appended to `local/claude.err`.

## Event mapping

| Claude `stream-json` | Contract event |
|---|---|
| `assistant.message.content[].text` | `text` block in `assistant_message` |
| `assistant.message.content[].tool_use` | `tool_use` block in `assistant_message` |
| `assistant.message.content[].thinking` | `thinking` block in `assistant_message` (`provider = "claude"`) |
| `user.message.content[].tool_result` | `tool_result` event (`name` resolved via `tool_use_id`) |
| Subagent lifecycle / activity | `user_note` (`kind: "subagent"`, `task` = subagent ID) and `local/subagent.beat` heartbeat for live activity tracking |
| `result` | Final `{"kind": "result", ...}` line (success or failure). One invocation **may emit multiple segments** (e.g. when Claude spawns a built-in background subagent, waits for it, and continues). Each segment's usage is attached to **that segment's last `assistant_message`** when `result` arrives: `prompt_tokens` = that reply's own `message.usage` (`input_tokens + cache_creation_input_tokens + cache_read_input_tokens`), `completion_tokens` and `total_tokens` = that segment's `result` totals. Earlier replies in the segment receive only their own `prompt_tokens` so live context readings stay accurate without double-counting `total_tokens`. |

**Event ordering**: events are emitted in strict **call → result → next reply** order. Although the translator holds back a reply briefly so usage from the upcoming `result` line can be attached, as soon as a `user` (`tool_result`) line arrives it **flushes the held reply first**. Otherwise `tool_result` would appear before its `tool_use`, breaking tool-unit pairing in the observer.

**While a subagent runs nothing is held**: the segment's `result` can arrive minutes later, so each main reply is stored right away with only its own `prompt_tokens`, and the observer shows it in the event stream like any other reply. The late `result`'s `completion_tokens` / `total_tokens` are added to the next reply stored in the same invocation (dropped if none follows). Subagent text and tool calls never enter the main log; only the start/finish notes do.

## Quota snapshots and usage limits

- **Quota snapshot (`local/quota.json`)**: `run.py` records the latest `rate_limit_event` from the stream into `local/quota.json` (see [`adapters/INTERFACE.md`](../INTERFACE.md#5-checklist-for-adapter-authors)) so clicking **tokens** in the observer displays current usage windows.
- **Holding until reset (`local/hold`)**: when a usage limit is hit, retrying immediately fails again. `run.py` detects limits first via `rate_limit_event` (`status` not starting with `allowed`, e.g. `rejected`, using `resetsAt`), and falls back to parsing limit error text (such as `resets 6pm (America/New_York)`, ignoring reset times more than 6 hours away).
- **Once recognized**: `run.py` returns an `error` explaining when quota resets and writes `local/hold` (`resetsAt + 2 minutes`). The runtime skips calling Claude and reports state `hold` until due. When the hold expires, if the conversation has not passed its idle TTL it resumes the same session without writing a new wake; if it expired (typical for a 5-hour window), the runtime starts a new conversation and writes a fresh wake. If no reset time can be parsed, no hold file is written and normal backoff applies.
- **Per-instance hold**: rate limits apply per account, but `local/hold` is stored per instance—other instances sharing the same account enter `hold` only after hitting the limit themselves.
