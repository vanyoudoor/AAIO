# `adapters/pi` — pi (`pi-coding-agent`) adapter

A black-box adapter following the same model as `adapters/claude/` and `adapters/codex/`: `instance/runtime/run.py` invokes `adapters/pi/run.py` once per turn, which launches `pi -p --mode json`, translates pi's JSONL stream line by line into contract events, and finishes with a `result` line. Sessions, models, and tools are all managed by `pi`.

This is the default adapter in AAIO and uses the official **pi** CLI. Install it separately with `npm install -g @earendil-works/pi-coding-agent` (Node.js 22.19.0+ for pi 1.10.0; see [`DEPLOY.md`](../../DEPLOY.md) for CLI setup notes). No wrapper script is required. With `model = ""`, `pi` uses its own configured default. To pin a provider and model, set `model = "provider/model-id"` (run `pi --list-models` to inspect options; do not pass `--provider` alone).

## How `pi` is invoked

```text
pi -p --mode json --session-dir <instance>/local/pi-sessions --session-id <runtime conversation id> [--model ...] [--thinking ...] ... -- <wake text>
```

- `cwd` is the instance workspace (`local/workdir`); `stdin` is `/dev/null`.
- **Sessions**: `pi`'s `--session-id` resumes an existing session or creates one with that ID, so the runtime's conversation ID (`local/session`) is passed directly with no separate mapping file. When the runtime switches conversations (idle TTL or `ops.py fresh`), the ID changes and `pi` starts a new session. Session files stay inside `<instance>/local/pi-sessions/` rather than `pi`'s shared session directory.
- A custom wrapper script only needs to forward its arguments to `pi` as-is and pass JSONL stdout through unchanged.
- The wake text is passed after `--`; if it begins with `@` (which `pi` treats as a file reference), a leading space is prepended.

## Global config block

Add or edit a block tagged `adapter = "pi"` in `<global dir>/config.toml` (the default template uses `[config1]`):

```toml
[config1]
adapter = "pi"
model = ""                 # empty = pi's default model; "provider/id" to select one
thinking = ""              # empty = pi's default; off / minimal / low / medium / high / xhigh / max
# command = "pi"           # default; point to a wrapper script (e.g. container or local server)
# extra_args = []          # extra arguments inserted before `--` and the wake text
# session_dir = ""         # override session directory (default: <instance>/local/pi-sessions)
# turn_timeout_minutes = 60
```

Create an instance with `recruit.py <path> --adapter pi` (or omit `--adapter`, since `pi` is the default for top-level managers).

## Running inside a container

You can point `command` at a wrapper script that invokes `pi` inside a container (for example via `podman --url ... exec ... pi`):

```toml
command = "/path/to/container-pi"      # forwards arguments to pi in the container and streams JSONL stdout
session_dir = "/work/.pi-sessions"     # session path visible inside the container (default: <instance>/local/pi-sessions)
```

- **Interrupting a turn**: killing the host PID namespace cannot reach processes running inside an external container. Before starting `pi`, the wrapper script should write a cleanup note to `$AAIO_INST/local/<name>.abort` (`{"argv": [...], "env": {...}}`; `AAIO_SESSION` carries the current conversation ID so only that session is stopped) and delete the file on normal exit. On timeout, `ops.py stop`, or the next tick after a crash, the runtime runs and deletes any `.abort` notes from outside the namespace (see [`adapters/INTERFACE.md`](../INTERFACE.md#5-checklist-for-adapter-authors)).
- **Exit code 78 (`EX_CONFIG`)**: if the wrapper exits with code `78` to signal a non-retryable configuration error (such as a missing socket or container), the adapter reports `permanent` so the runtime stops immediately and reports the failure. Other non-zero exits are classified as `transient`.

## Event mapping

| `pi` JSONL event | Contract event |
|---|---|
| `message_end` (`role = assistant`) | One `assistant_message`: `thinking` → `thinking` block (`provider = "pi"`, raw text base64-encoded), `text` → `text`, `toolCall` → `tool_use` (keeping `pi`'s call ID) |
| `tool_execution_end` | `tool_result` (text output, `isError`; bash exit code from `structuredContent.exit_code`) |
| `message_update`, `turn_*`, `agent_*`, `auto_retry_*`, etc. | Not logged |

**Usage**: each `pi` assistant reply reports usage for **that single request**, matching the contract directly: `prompt_tokens = input + cacheRead + cacheWrite`, `completion_tokens = output`, `total_tokens = totalTokens`, attached to every reply.

## Success and failure

When `pi` fails, **its process exit code can still be `0`**: an unreachable upstream or API error may surface only as `stopReason: "error"` plus `errorMessage` in the final reply after `pi`'s own `auto_retry_*` attempts. Therefore:

- If the last assistant reply has `stopReason` of `error` or `aborted`, the turn fails. When `errorMessage` indicates `unauthorized`, `invalid api key`, `invalid_request_error`, `model_not_found`, or an unknown CLI option, it is marked `permanent` (the runtime stops immediately); otherwise it is `transient` (retried per the backoff table).
- Otherwise, exit code `0` with `agent_end` or `agent_settled` observed means success; any other outcome (killed process, failed launch) is `transient`, with the stderr tail included in the error message.
- Full stderr is appended to `local/pi.err`.

## Current limitations

- Automatic rate-limit holding (`local/hold`) and account quota snapshots (`local/quota.json`) are not yet implemented for `pi`.

## Testing

Set `AAIO_TEST_PI_CMD` to replace the default `pi` command; the regression suite (`dev/tests/regress.py`, group `p`: `p1`–`p5`) uses `adapters/pi/fake-pi.py` without calling real models.
