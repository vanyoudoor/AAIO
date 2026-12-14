# Adapter interface

An adapter (`adapters/<name>/`) and the runtime (`instance/runtime/run.py`) communicate solely through the interface defined in this document and the event schema in [`adapters/contract/events.json`](contract/events.json). Follow [§6](#6-connecting-an-adapter-step-by-step) to add a new adapter without modifying core manager or runtime code.

## 1. Where an adapter fits

AAIO splits the runtime into **three loosely coupled responsibilities**:

1. **Connecting external CLIs (`adapters/<name>/`)** — wrapping a specific coding CLI (`pi`, `claude`, `codex`, or experimental `agy`), managing its session mapping, and translating one CLI turn into contract events.
2. **Messaging and waking (`instance/`, with `instance/runtime/` deployed into each instance)** — managing long-lived instances, registries, concurrency locks, `inbox/`/`outbox/` delivery, budgets, per-tick wake decisions, and SQLite event logging.
3. **Observing and operating (`observer/`)** — local web UI and HTTP backend for inspecting disk state, sending messages, running user-triggered operations, and hosting optional background **Jobs** (separate from regular turns).

Between the instance runtime (`instance/runtime/`) and an adapter (`adapters/<name>/`):

- **Runtime structure**: registry tree, `inbox/`/`outbox/`, `local/events.db`, budgets, concurrency locks, timeouts, and state files.
- **Adapter**: a directory with a `MANIFEST.toml`, an entry script `run.py`, and any adapter-specific helpers (such as quota readers or custom tools).
- **Shared event schema**: locked in [`adapters/contract/events.json`](contract/events.json).

## 2. Directory layout of an adapter

```text
adapters/<name>/
  MANIFEST.toml   Declares which files copy into instances, which global scripts (if any)
                  to install, and which external commands to check on the host
  run.py          Entry script (required)
  tools/          Tools for a custom event-driven adapter (optional; black-box adapters
                  use their CLI's own tools and omit this)
  README.md       Adapter notes: config keys, event mapping, quota/limit behavior
                  (recommended; see adapters/pi/README.md or adapters/claude/README.md)
  *.py            Optional helper modules copied into the instance (e.g. codex_quota.py)
                  or test fakes kept in the repo (e.g. fake-pi.py, not copied into instances)
```

## 3. How the runtime invokes `run.py`

When `instance/runtime/run.py` decides to wake an instance, it starts:

```text
<python> <instance>/adapter/run.py <instance dir>
```

> **PID namespace isolation on Linux**: when unprivileged user namespaces are available, the runtime runs:
> `unshare --pid --fork --mount-proc --kill-child -- <python> <instance>/adapter/run.py <instance>`
> (see `namespace_prefix()` in `instance/runtime/run.py`) and sets `AAIO_IN_NAMESPACE=1`. On timeout or interruption, killing the outer `unshare` process (`SIGKILL`) lets the kernel reap every process in the turn—the adapter, its CLI child, and any grandchildren—at once. This isolates process lifetimes for clean cleanup; it is **not** a filesystem sandbox. When PID namespaces are unavailable (e.g. macOS or restricted Linux kernels), the runtime starts `run.py` directly in its own process group.

- **Working directory (`cwd`)**: the model's workspace directory (the deploy directory recorded in `local/workdir`). The runtime sets `cwd` before spawning `run.py`; do not `chdir` or assume another path.
- **Environment**: the runtime exports `AAIO_INST` (instance `.aaio` directory path) and `AAIO_SESSION` (current conversation ID), plus `AAIO_IN_NAMESPACE=1` when wrapped in a PID namespace. Child processes and wrapper scripts inherit these variables.
- **stdin**: one JSON line `{"prompt": "<wake text>"}`, then closed. `prompt` is the latest wake (`user_message`) of the current conversation — on a retry, the same one again. Other inputs come from disk (`local/session`, `local/config`, `local/home`).
- **stdout**: **one JSON object per line**, flushed immediately:
  ```json
  {"kind": "event",  "event": {"type": "assistant_message", "payload": {"blocks": [ ... ]}}}
  {"kind": "result", "ok": true,  "cleanup": ["running/abc123.json"]}
  ```
  - `kind: "event"`: a newly produced event in chronological order (`stop` and optional `usage` belong inside `event.payload`, per [`adapters/contract/events.json`](contract/events.json)). `instance/runtime/run.py` validates and writes each event as it arrives. **Always stream line by line instead of buffering until exit**: if a turn is interrupted or timed out mid-run, already-emitted events are preserved in the log.
  - `kind: "result"`: **the final line** (exactly one).
    - Success: `{"kind": "result", "ok": true}` (optional `"cleanup": [...]` lists temp files relative to the instance dir to delete **after** the log is committed).
    - Failure: `{"kind": "result", "ok": false, "error": {"class": "transient" | "permanent", "message": "..."}, "cleanup": [...]}`.
    - Stepping aside (e.g. an external session lock is held): `{"kind": "result", "ok": true, "busy": true}`—the runtime records no error and retries per the backoff table.
    - **Concurrency locks are not the adapter's concern**: the runtime acquires a global slot before calling `run.py` and holds it for the entire turn.
- **stderr**: write diagnostics freely. The runtime appends adapter stderr to `local/<adapter>.err` (adapters may also write their CLI stderr there) and includes a short excerpt on errors.

## 4. Division of responsibilities

| Task | Owner |
|---|---|
| Deciding whether to wake (backoff, stall, hold, batching, TTL conversation switch) | `instance/runtime/run.py` |
| Writing the wake event (`user_message`) into `local/events.db` | `instance/runtime/run.py` |
| Validating and storing streamed events line by line (including >1 MB payloads in `event_blobs`) | `instance/runtime/run.py` |
| Delivering `outbox/`, debiting `local/budget.db`, and nudging `watch.py` | `instance/runtime/deliver.py` and `instance/runtime/budget_ledger.py` |
| Writing `local/status.json`, `inbox/ERROR.md`, and `STALLED.md` | `instance/runtime/run.py` |
| Acquiring and holding the global concurrency lock (`get_lock.py`) for the whole turn | `instance/runtime/run.py` |
| Enforcing per-turn timeouts (`turn_timeout_minutes` in the global config block, default 60 min) | `instance/runtime/run.py` (**the only timeout gate**) |
| Reading the selected block in `<global dir>/config.toml` and invoking the CLI/model | `adapters/<name>/run.py` |
| Managing CLI session creation/resume and translating CLI output into contract events | `adapters/<name>/run.py` |
| Providing or delegating model tools and running the model/tool round trip | `adapters/<name>/run.py` (or the wrapped CLI) |

**Hard rule: only `instance/runtime/run.py` touches `local/events.db`.** Black-box adapters never open it: they get the wake text on stdin and print events to stdout. This keeps the database schema in one place and ensures switching adapters cannot corrupt logs. The runtime validates every received event against [`adapters/contract/events.json`](contract/events.json); non-conforming events are rejected and mark the tick as an `error`.

> **Regular turns vs. built-in Jobs**: An adapter turn is bounded by `turn_timeout_minutes` and cleaned up when the turn finishes or is interrupted. Long-running background commands that outlive a turn use `./.aaio/ops.py jobs`, which submits tasks to the observer's **Jobs** executor in `serve.py`. Jobs run outside the CLI sandbox on the host, require the user to explicitly enable **Jobs** in the observer, keep running when browser tabs close, and are interrupted if **Jobs** is turned off or `serve.py` stops. Adapters do not manage Jobs.

## 5. Checklist for adapter authors

`instance/runtime/run.py` handles waking, logging, delivery, locking, and state. Every adapter must handle the following itself:

1. **Python entry point**: `instance/runtime/run.py` always launches `<instance>/adapter/run.py` with `sys.executable`, passing the absolute instance `.aaio` path as `argv[1]`. To wrap a non-Python CLI, write a thin Python `run.py`.
2. **Use inherited `cwd`**: `cwd` is already set to the workspace (`local/workdir`).
3. **Read turn inputs**: the wake text is `prompt` in the JSON line on stdin. From disk read `local/session` (current conversation ID), `local/config` (config block name), and `local/home` (path to the global directory containing `config.toml`).
4. **Emit valid, flushed JSONL**: print one JSON object per line and flush after each line. Non-JSON stdout lines are ignored (send diagnostics to stderr). Validate your events against [`adapters/contract/events.json`](contract/events.json).
5. **Emit exactly one final `result` line**:
   - `{"kind": "result", "ok": true}` — turn succeeded.
   - `{"kind": "result", "ok": true, "busy": true}` — temporarily unable to proceed; runtime retries without recording an error.
   - `{"kind": "result", "ok": false, "error": {"class": "transient" | "permanent", "message": "..."}}` — `transient` retries per the backoff table; `permanent` stops immediately and reports (for bad config, invalid options, unknown model, etc.). When unsure, use `transient`.
6. **Concurrency locks and `local/hold`**: do not acquire `get_lock.py` yourself—the runtime already holds a slot. If the upstream CLI hits a rate/usage limit with a known reset timestamp, return an `error` as usual and write `{"until": <unix_ts>, "reason": "..."}` to `local/hold`. The runtime checks `local/hold` before future ticks, enters `hold` state without calling the adapter, and resumes automatically once due (expired, malformed, or >8-day notes are ignored; see `note_limit()` in `adapters/claude/run.py`).
7. **Outbox messages**: models send messages by writing files into `outbox/` (with `to: <name>` headers). Adapters must never write directly into another instance's `inbox/`; that bypasses registries and budgets.
8. **Session mapping and pre-start marker**: `local/session` holds the runtime's conversation ID and changes whenever the idle TTL expires or `ops.py fresh` is used. Map it to your CLI's session/thread ID and keep a marker file (for example `local/claude.session` or `local/codex.session`). **Write the marker before launching the CLI**: if a turn is killed mid-startup and the marker was not written, the next tick will retry creating the same session ID and fail with an "already in use" / duplicate-session error every tick. If a resume fails with a missing or already-in-use session **before any event has been emitted in this tick**, fall back once to a brand-new CLI session.
9. **Idempotency across retries**: the runtime retries failed turns per the backoff table and re-runs interrupted turns recorded in `local/inflight`. Resuming an ongoing conversation (`--resume`, `--session-id`, `exec resume`, `--conversation`) must work cleanly on repeat ticks.
10. **Processes, orphans, and container cleanup (`.abort`)**: the runtime runs the adapter in a new process group (and PID namespace when supported) and records `local/adapter.pid`. Any long-lived child processes must stay in that process group or write their PID to `local/<name>.pid` so `kill_orphans()` can clean them up. For processes unreachable by host namespace killing (such as commands run inside an external container via `podman --url`), the wrapper script should write `$AAIO_INST/local/<name>.abort` containing `{"argv": [...], "env": {...}}` before launching the CLI and delete it on normal exit. On timeout, next tick after crash, or `ops.py stop`, the runtime kills the namespace first and then runs and deletes any `local/*.abort` notes outside the namespace (using `AAIO_INST` and `AAIO_SESSION`).
11. **Temporary file cleanup**: list temporary files (paths relative to the instance dir) in `result.cleanup`; the runtime deletes them only after writing the log.
12. **Optional `usage`**: attaching `usage` to `assistant_message` gives the observer an exact context anchor (`prompt_tokens`) and cumulative token totals (`total_tokens`). Omitting it is still contract-compliant; the observer falls back to character-based estimates.
13. **Optional quota snapshot (`local/quota.json`)**: if your CLI exposes account/provider quota, atomically overwrite `local/quota.json` with:
    ```json
    {
      "ts": 1760000000,
      "source": "<adapter name>",
      "status": "allowed | allowed_warning | rejected",
      "resets_at": 1760018000,
      "windows": [
        {"name": "five_hour", "utilization": 0.81, "resets_at": 1760018000}
      ]
    }
    ```
    `utilization` is the used fraction (`0`–`1`); unknown fields may be `null` or omitted. If absent, the observer displays quota as unavailable without error (see `save_quota()` in `adapters/claude/run.py`).

## 6. Connecting an adapter, step by step

After these five steps, `recruit.py --adapter <name>` can create instances using your adapter without editing any code in `instance/`.

### Step 1: Create `adapters/<name>/MANIFEST.toml`

`recruit.py` copies instance files according to `MANIFEST.toml`, and `init.py` uses it to check external command dependencies and install any optional global scripts.

```toml
name = "mytool"                        # display name (defaults to directory name)
requires = ["mytool"]                  # host commands checked by init --check and recruit (warn only; never auto-installed)
config_keys = ["model", "command"]     # documentation hint: keys this adapter reads in its global config block
# global = ["helper.py"]               # optional shared scripts installed into the global dir (rarely needed)

[[copy]]                               # files copied into each instance (from: relative to adapter dir; to: relative to instance dir)
from = ""
to = "adapter"
files = ["run.py"]
```

### Step 2: Write `adapters/<name>/run.py`

Below is a minimal runnable skeleton. For real CLI wrappers, copying an existing adapter such as [`adapters/pi/run.py`](pi/run.py) or [`adapters/claude/run.py`](claude/run.py) is usually faster.

```python
#!/usr/bin/env python3
"""Minimal adapter: acknowledge a wake without exposing the prompt."""
import json
import sys
from pathlib import Path


def emit(message: dict) -> None:
    print(json.dumps(message, ensure_ascii=False), flush=True)      # one JSON per line, flushed


def read_prompt() -> str:
    """The wake text: the runtime writes one JSON line {"prompt": ...} on stdin and closes it."""
    try:
        return str(json.loads(sys.stdin.read() or "{}").get("prompt") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def main() -> int:
    inst = Path(sys.argv[1]).resolve()
    text = "Wake received." if read_prompt() else "No wake found."
    emit({"kind": "event", "event": {"type": "assistant_message",
                                     "payload": {"blocks": [{"kind": "text", "text": text}]}}})
    emit({"kind": "result", "ok": True})                                # final line (exactly one)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

### Step 3: Add a config block

In the repo-root [`config.toml`](../config.toml) template (and in your `<global dir>/config.toml`), add a `[configN]` block tagged with `adapter = "mytool"`. `recruit.py --adapter mytool` matches blocks by this tag and rejects mismatched selections.

### Step 4: Test in an isolated directory

Write a fake CLI stand-in (modeled on `adapters/pi/fake-pi.py` or `adapters/claude/fake-claude.py`, selected via an environment variable such as `AAIO_TEST_MYTOOL_CMD`) and add regression cases in `dev/tests/regress.py` (alongside groups `e`, `h`, `y`, and `p` for `claude`, `codex`, `agy`, and `pi`). Then smoke-test an isolated instance without touching your real home directory:

```bash
trial=$(mktemp -d /tmp/mytool.XXXXXXXX) || exit 1
python3 instance/init.py --home "$trial/home" --bin "$trial/bin" &&
  python3 instance/recruit.py "$trial/demo" --adapter mytool --home "$trial/home" &&
  echo "hello" > "$trial/demo/.aaio/inbox/0001.md" &&
  python3 "$trial/demo/.aaio/runtime/run.py" "$trial/demo/.aaio"
```

### Step 5: Document the adapter

Add `adapters/<name>/README.md` (modeled on [`adapters/pi/README.md`](pi/README.md) or [`adapters/claude/README.md`](claude/README.md)) describing how the CLI is invoked, which config keys it reads, how events and usage map to the contract, and any quota or error-handling details.

### Reading the event log

- **Database**: `<instance>/local/events.db` (SQLite), tables `sessions`, `events`, and `event_blobs`. `events.payload` is **gzipped JSON**; payloads over 1 MB are stored in `event_blobs` with a `_blob_ref` placeholder in the event.
- **Current conversation**: read the ID from `<instance>/local/session` and query `WHERE session_id=?`.
- **Read-only access**: open with `file:...?mode=ro`. Only `instance/runtime/run.py` writes to the database.
- **Model filtering**: if you build an event-driven adapter that feeds stored events back to a model, exclude `error` and `user_note` (they are for humans only).

### Sending messages (`outbox/`)

Models send messages by writing a file into `outbox/` with consecutive `key: value` headers at the top, followed by a blank line and the body:

```markdown
to: recipient-name

Body...
```

- `to:` takes a bare instance name (names are unique across the whole tree; if duplicate names exist, delivery is refused and conflicts are reported). Legacy path forms (`name/name`, `/name/...`, `..`, `.`) are still accepted for compatibility.
- Each delivered message costs one unit of the sender’s persistent balance, down to zero. The recipient gets the remaining value, optionally capped by `budget: n`. Zero delivers without waking. Do not write `from:`—the runtime adds the sender's name on delivery.
- At the end of each tick, `instance/runtime/run.py` runs `deliver.py` to deliver `outbox/`, moving sent originals to `sent/`. Undeliverable messages remain in `outbox/` and are reported once. Never write directly into another instance's `inbox/`.

## 7. Two adapter styles

- **Black-box** (`pi`, `claude`, `codex`, `agy`—all built-in adapters): the wrapped CLI owns its own sessions and tools; `local/events.db` is a read-only event mirror. The runtime wakes the adapter, logs translated events, delivers `outbox/`, and updates state without touching the CLI's internal tool loop. Adapters that cannot expose `thinking` or `tool_use` simply omit them, and the observer degrades display cleanly per the contract.
- **Event-driven** (supported for custom adapters): `local/events.db` is the source of truth. `run.py` reads the log, projects a model request, invokes the model, executes its own `tools/` round trip within the turn, and streams the resulting events to stdout.

## 8. Design principles

1. **Tools belong to the adapter**: an external CLI uses its own tools, and a custom event-driven adapter brings its own `tools/` directory. The runtime does not execute model tools or inspect tool pairing.
   - Consequence: sandboxing and approvals belong to the wrapped CLI, while **turn timeouts belong solely to the runtime** (`turn_timeout_minutes` in the global config block, default 60 minutes). Event richness varies by CLI (some emit `thinking`, `tool_use`, and `tool_result`; others emit less), and the observer renders whatever the contract provides.
2. **Consistent entry names and pointers**: both the runtime entry (`<instance>/runtime/run.py`) and the adapter entry (`<instance>/adapter/run.py`) are named `run.py`. `recruit.py --adapter <name>` installs the chosen adapter per its `MANIFEST.toml` and records the name in `local/adapter`.

## 9. Current built-in layout

- **Repository structure**:
  - `adapters/`: four built-in black-box adapters (`pi/`, `claude/`, `codex/`, and experimental `agy/`), each with `MANIFEST.toml`, `run.py`, `README.md`, and a `fake-*.py` test stand-in (`codex/` also includes `codex_quota.py`); plus this document and `contract/` (`events.json`, `README.md`).
  - `instance/runtime/`: `run.py` (per-tick orchestration and SQLite writer), `deliver.py`, `budget_ledger.py`, `inbox_read_evidence.py`, the instance helpers `roster.py`, `ops.py`, `jobs_client.py`, and three role templates (`IDENTITY.manager.md`, `IDENTITY.worker.md`, `IDENTITY.chatbot.md`).
  - `instance/`: `init.py`, `recruit.py`, `watch.py`, `registry.py`, `get_lock.py`, `uninstall.py`.
  - In an instance, the runtime scripts are deployed to `.aaio/runtime/` and the adapter's files to `.aaio/adapter/`.
- **Single call per tick**: `instance/runtime/run.py` decides whether to wake, invokes `<instance>/adapter/run.py` once, streams and validates its events, delivers `outbox/`, and updates state. If `instance/runtime/run.py` is killed mid-turn, `local/inflight` triggers recovery on the next tick.
- **Role-based identity files**: `recruit.py` installs `instance/runtime/IDENTITY.<role>.md` (`manager`, `worker`, or `chatbot`) as `IDENTITY.md` at the instance root. For `manager` and `worker` instances, the runtime does not inject `IDENTITY.md` into a system prompt—the wake message instructs the model to read it. For `chatbot` instances, inbox headers are stripped and merged into a plain user turn without system instructions.
- **Centralized configuration**: instances do not have their own `config.toml`. `local/config` holds a single-line block name pointing into `<global dir>/config.toml` (empty or missing falls back to the first config block). All adapter keys and `turn_timeout_minutes` live in that global block.
- **Execution chain**: `watch.py` (one resident process scanning registries where `scan = true`) runs `<instance>/runtime/run.py` → `instance/runtime/run.py` runs `<instance>/adapter/run.py` (with `cwd` set to `local/workdir`) → the adapter runs the coding CLI and streams contract events → `instance/runtime/run.py` validates and stores events, delivers `outbox/`, and updates `local/status.json`.
