# `adapters/agy` — Google Antigravity CLI adapter (experimental)

An experimental black-box adapter following the same model as `adapters/codex/`: `instance/runtime/run.py` invokes `adapters/agy/run.py` once per turn, which launches `agy --output-format stream-json ... -p <wake text>`, translates `agy`'s NDJSON stream line by line into contract events, and finishes with a `result` line. Sessions, models, and tools are all managed by `agy`.

## How `agy` is invoked

```text
new conversation: agy --output-format stream-json --dangerously-skip-permissions [--model ...] ... -p <wake text>
continuing:       agy --output-format stream-json --dangerously-skip-permissions --conversation <id> ... -p <wake text>
```

- `cwd` is the instance workspace (`local/workdir`); `stdin` is `/dev/null`.
- **Sessions**: `agy` issues its own conversation ID in the `init` event. `local/agy.session` stores two lines: the runtime's conversation ID (`local/session`) and `agy`'s conversation ID. Line 1 is written before launch and line 2 as soon as `init` arrives. When the runtime switches conversations (idle TTL or `ops.py fresh`), a new conversation starts. If a `--conversation` ID is missing, `agy` warns on stderr and starts a new conversation automatically; `run.py` still records the new ID from `init`.
- Login and available models are managed by the `agy` CLI itself (see [`DEPLOY.md`](../../DEPLOY.md) for CLI setup notes); run `agy models` to inspect available models.

## Global config block

Add or uncomment a block tagged `adapter = "agy"` in `<global dir>/config.toml` (the template uses `[config6]`):

```toml
[config6]
adapter = "agy"
model = ""                 # empty = agy's default; run `agy models` to list available models
effort = ""                # empty = default; low / medium / high / xhigh / max
mode = ""                  # empty = default; accept-edits / auto / plan
permissions = ""           # empty = --dangerously-skip-permissions (unattended runs); "ask" = omit it (stalls on tools needing approval)
sandbox = false            # true = pass --sandbox (restricted terminal)
# command = "agy"          # override executable or point to a wrapper script
# extra_args = []          # extra arguments inserted before -p
# turn_timeout_minutes = 60
```

## Event mapping

| `agy` NDJSON (`step_update` / `step_type`) | Contract event |
|---|---|
| `agent_response` (`text_delta` chunks; `DONE` carries usage) | Assembled into one `assistant_message` (`text` block + `usage`). A response with no text (only starting tools) is not emitted on its own; its usage is attached to the following `tool_use` reply |
| `tool` (`ACTIVE`) | `tool_use` (`name = tool_name`, `input = tool_info.parameters`) |
| `tool` (`DONE` / `ERROR`) | `tool_result` (`output` or `error.message`; for `run_command`, `Command exited with code N` populates `exit`, and `\r\n` is normalized to `\n`) |
| `subagent` / `subagent_info` (`ACTIVE` / `DONE` / `ERROR`) | `tool_use` + `tool_result` (surfaces `role`, `type_name`, `initial_prompt`, `conversation_id`, `log_uri`, and duration) |
| `user_input`, `system_message`, etc. | Not logged |
| `result` (`SUCCESS` / other) | Success / failure; `invalid model selection`, unknown models, and bad flags are `permanent`, the rest `transient` |

- **No `thinking` blocks**: the stream reports only `thinking_tokens` (not raw thinking text), so no `thinking` blocks are emitted.
- **Usage**: each `agent_response` step reports usage for **that single request** (`prompt_tokens = input_tokens + cache_read_tokens`, `total_tokens = prompt_tokens + output_tokens`), so both context estimates and cumulative token totals in the observer are exact.
- **Stream-only logging**: `agy`'s internal local transcript directories are intentionally not read because their layout can vary across machines and versions. Anything omitted from the NDJSON stream (such as `write_file`/`edit_file` bodies, raw thinking, or system reminders) is simply absent from the event log.
- **Inbox read-evidence backfill**: `agy`'s `read_file` stream output reports only a line/byte summary without file contents. When `read_file` reads a message inside this instance's `inbox/` in full (with only the path parameter), `run.py` appends the file's contents to the logged `tool_result` so the runtime's automatic inbox archiving can verify it was read. Other files are not backfilled.
- **Tool call IDs**: prefixed as `ag<ms>-s<step>` to stay unique across turns.
- **Diagnostics**: stderr is appended to `local/agy.err`.

## Quota snapshot and usage limits

After each turn, `run.py` executes `agy --output-format stream-json -p /usage` once (a local slash command with no model call, typically ~2 seconds, capped at 30 seconds) and writes quota data from `command_result` into `local/quota.json`, which the observer displays when **tokens** is clicked:

- `agy` tracks quota **per model group** (models in a group share one 5-hour + weekly quota, e.g. Gemini models vs. Claude/GPT models). The active model is taken from `model` in the config block or, if unset, from `agy`'s user settings file. When the model matches a group description, only that group is written (`5h` → `five_hour`, `weekly` → `seven_day`, `utilization = 1 - remaining_fraction`); otherwise all groups are written with group prefixes.
- `status`: `rejected` when the tightest window has 0 remaining, `allowed_warning` under 10%, otherwise `allowed`.
- If the turn **failed** and the active group is `rejected`, `run.py` writes `local/hold` (`reset time + 1 minute`) and formats the error message with the group name and reset time. The runtime skips invoking `agy` until due.
- If `/usage` fails, times out, or returns no `command_result`, the previous snapshot is preserved and the turn's result is unaffected.

## Testing

Set `AAIO_TEST_AGY_CMD` to replace the `agy` command; the regression suite (`dev/tests/regress.py`, group `y`: `y1`–`y5`) uses `adapters/agy/fake-agy.py` without calling real models.
