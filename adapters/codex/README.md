# `adapters/codex` — OpenAI Codex CLI adapter

A black-box adapter following the same model as `adapters/claude/`: `instance/runtime/run.py` invokes `adapters/codex/run.py` once per turn, which launches `codex exec --json`, translates Codex's JSONL stream line by line into contract events, and finishes with a `result` line. Sessions, models, and tools are all managed by Codex CLI.

Both `run.py` and `codex_quota.py` are copied into each instance's `adapter/` directory per `MANIFEST.toml`.

## How `codex` is invoked

```text
new conversation: codex exec                 --json --skip-git-repo-check <sandbox> [-m model] ... <wake text>
continuing:       codex exec resume <thread> --json --skip-git-repo-check <sandbox> [-m model] ... <wake text>
```

- `cwd` is the instance workspace (`local/workdir`); `stdin` is `/dev/null` (otherwise `codex` waits on stdin).
- **Sessions**: Codex assigns its own thread ID. `local/codex.session` stores two lines: the runtime's conversation ID (`local/session`) and the Codex thread ID. Line 1 is written before launch and line 2 as soon as `thread.started` arrives. When the runtime switches conversations (idle TTL or `ops.py fresh`), a new thread starts. If `resume` fails with `no rollout found` or `thread not found` before any event is emitted in this tick, `run.py` retries once with a brand-new thread.

## Global config block

Add or uncomment a block tagged `adapter = "codex"` in `<global dir>/config.toml` (the template uses `[config4]`):

```toml
[config4]
adapter = "codex"
model = ""                 # empty = model from Codex CLI's own configuration
sandbox = ""               # empty = danger-full-access; also workspace-write / read-only; "bypass" = --dangerously-bypass-approvals-and-sandbox
reasoning_effort = ""      # empty = Codex default; low / medium / high ...
profile = ""               # passes -p <profile> to Codex CLI
codex_home = ""            # empty = Codex CLI's default home; set an alternate path to switch account/provider config (sets CODEX_HOME)
# quota_home = ""          # read-only quota/rollout source; defaults to codex_home / CODEX_HOME (or Codex CLI's default home)
# command = "codex"        # override executable or point to a wrapper script
# extra_args = []          # extra arguments inserted before the wake text
# turn_timeout_minutes = 60
```

Providers, `model_providers`, and credentials live in Codex CLI's own configuration (see [`DEPLOY.md`](../../DEPLOY.md) for CLI installation and authentication notes). The default executable is the official CLI (`npm install -g @openai/codex`); no wrapper is required.

`sandbox` defaults to `danger-full-access` because instances must write inside `.aaio/outbox/` and their workspace without interactive approval; `approval_policy` is fixed at `never`.

## Event mapping

| Codex JSONL event | Contract event |
|---|---|
| `agent_message` | `text` block in `assistant_message` |
| `reasoning` | `thinking` block (`provider = "codex"`, raw text base64-encoded) |
| `command_execution` | `item.started` → `tool_use` (`shell`, `{command}`); `item.completed` → `tool_result` (output, exit code) |
| `file_change`, `mcp_tool_call`, `web_search`, `todo_list` | `tool_use` (`apply_patch`, `mcp:<server>.<tool>`, `web_search`, `update_plan`) + `tool_result` |
| Item-level `error` | Logged as a warning in `local/codex.err` (not a fatal tick error) |
| `turn.completed` | Turn success; usage attached to the last reply |
| `turn.failed` / top-level `error` | Turn failure; `invalid_request_error` and similar are `permanent`, the rest `transient` |

- **Usage**: some Codex CLI versions (observed on 0.177.4) report **cumulative thread totals** on resumed turns. When the local rollout confirms both counters, `run.py` subtracts earlier turn totals so only this turn's delta is recorded; otherwise reported usage is used as-is (without rollout data, a cumulative CLI may overstate resumed-turn cost). `completion_tokens` and `total_tokens` are attached to the final reply.
- **Exact `prompt_tokens`**: tracked from Codex's local rollout under `quota_home` / `CODEX_HOME` (`token_count.info.last_token_usage.input_tokens`, cache included). Each new reading is attached once to the next emitted reply (one step behind mid-turn because Codex writes after each request; the turn's last reply waits up to 1 second for the final reading so it is exact). If the rollout is unreadable, `prompt_tokens` is omitted and the observer falls back to character-based estimates.
- **Tool call IDs**: Codex resets item IDs to `item_0` on each turn, so `run.py` adds a per-call prefix (`cx<ms>-item_3`) to prevent cross-turn collisions.
- **Code mode** (Codex 0.177+ models with `tool_mode = code_mode_only`): although the model invokes tools via JS inside `exec`, `codex exec --json` still emits each nested tool invocation as a normal item (e.g. `mcp_tool_call`), so mapping is unchanged; the intermediate JS source does not appear in the stream.
- **Binary media excluded from logs**: base64 `image` / `audio` blocks inside `mcp_tool_call` results are replaced in the event log with a short placeholder (`<audio raw data, about N bytes, omitted from the log>`); the model still receives the original data.
- **Diagnostics**: stderr and item warnings are appended to `local/codex.err`.

## Quota snapshot (`codex_quota.py`)

After each `codex exec`, `codex_quota.py` reads the latest `token_count.rate_limits` written locally for the current thread and maps the 300-minute and 10080-minute windows to `five_hour` and `seven_day` in `local/quota.json` (visible by clicking **tokens** in the observer). Only records written after this call started are accepted (preserving their sample timestamp). If nothing new is readable, the previous snapshot is kept and missing data is never treated as 0%. No extra network requests are made.

A standard CLI run follows `codex_home`, inherited `CODEX_HOME`, or Codex CLI's default home. If a wrapper script in `command` overrides `CODEX_HOME` internally, set `quota_home = "/path/to/codex-state"` to point at the directory containing its `state_*.sqlite` and `sessions/`. `quota_home` is read-only and does not change the directory or account used to launch Codex.

## Usage limits

When a turn fails with a usage-limit error (containing `limit`), `run.py` looks first for the reset timestamp of an exhausted (`utilization >= 1`), unexpired window in `local/quota.json`, falling back to `try again at ...` / `try again in ...` in the error text. It writes `local/hold` (`reset time + 2 minutes`) and rewrites the error message in plain wording. The runtime skips invoking Codex while in `hold` state and resumes automatically when due.

## Testing

Set `AAIO_TEST_CODEX_CMD` to replace the `codex` command; the regression suite (`dev/tests/regress.py`, group `h`: `h1`–`h4`) uses `adapters/codex/fake-codex.py` without calling real models.
