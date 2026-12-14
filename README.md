# AAIO

*Agent · Adapter · Instance · Observer*

A local runtime for long-lived coding-agent instances. Rather than implementing a model loop or replacing your coding CLI, it gives existing coding CLIs (`pi`, Claude Code, Codex, and experimental Antigravity) a persistent **instance** — a workspace directory with its own `.aaio/` folder for identity, notes, inbox/outbox, and event logs — and lets multiple instances coordinate in a manager/worker tree.

The system separates **three loosely coupled responsibilities**:

1. **Connecting external CLIs** — wrapping each coding CLI (`pi`, `claude`, `codex`, and experimental `agy`) and translating its turns into contract events.
2. **Messaging and waking** — managing long-lived instances, registries, concurrency locks, inbox/outbox delivery, budgets, and per-tick wake and execution orchestration.
3. **Observing and operating** — a local web UI and HTTP backend for inspecting disk state, sending messages, running user-triggered operations, and hosting optional background **Jobs**.

In the repository, those responsibilities live in **three source directories**, one per part of AAIO (Agent · Adapter · Instance · Observer):

| Directory | Role |
|---|---|
| `adapters/<name>/` | One adapter per coding CLI (`pi` by default; also `claude`, `codex`, and experimental `agy`): gets the wake text on stdin, runs one CLI turn, and streams contract events. `adapters/INTERFACE.md` and `adapters/contract/` define what an adapter must do. |
| `instance/` | Instance management: initializes the global directory, recruits/upgrades/switches/removes instances, manages registries and concurrency locks, and runs the watcher (`watch.py`). `instance/runtime/` holds what is deployed into every instance: per-tick wake decision and turn orchestration (`run.py`), SQLite logging and event validation, `outbox/` delivery, read evidence, budgets, `ops.py`, `roster.py`, `jobs_client.py`, and the identity templates |
| `observer/` | Local web UI (`serve.py`, which also hosts the optional **Jobs** executor in `jobs.py`) and HTTP backend (`observer.py`); reads disk state, writes user messages into `inbox/`, and runs user-triggered controls (`watch.py`, `registry.py`, `ops.py`, `recruit.py`) |

The layers stay loosely coupled through disk state and [`adapters/contract/events.json`](adapters/contract/events.json), with explicit lightweight links where needed: `observer/observer_data.py` imports read-evidence and budget helpers from `instance/runtime/` so UI state matches the runtime's rules; the runtime passes the wake text to the adapter on stdin (`{"prompt": …}`), so adapters never open `local/events.db`; and observer controls invoke `ops.py`, `recruit.py`, `watch.py`, and `registry.py`. Regular messaging, waking, and turns do not need the web server at all — optional **Jobs** hosted by `serve.py` are the only exception (stopping `serve.py` stops active **Jobs**).

> **Requires Python 3.11+** (for the stdlib `tomllib`). Run scripts from the repository with `python3` (for example `python3 instance/init.py` or `python3 setup.py`), because extracting a ZIP archive can drop execute permissions. Running `init.py` sets execute bits on installed copies and places six executable entries in `~/.local/bin` (configurable with `--bin`), backed by a `>= 3.11` interpreter link (`<global dir>/bin/python`).

---

## Before the first run

- **Trusted local use only.** This is an automation tool for a single user on a trusted machine. Instances can run shell commands and modify files with your permissions, and model requests may call paid external APIs. Start in a separate user account or container with an empty or throwaway workspace, and do not expose files an instance does not need.
- **Unattended execution and no filesystem sandbox.** By default, `pi` has no command approval prompt, and the default unattended configurations for `claude`, `codex`, and `agy` skip approvals or allow broad write access. On Linux, PID namespaces (`unshare`) are used to reap subprocesses cleanly on timeout or interruption — **not** to isolate files.
- **Observer has no authentication.** The observer binds only to `127.0.0.1` with no login. Never expose it directly to a public network; reach it remotely over an SSH tunnel.
- **Keep state out of Git.** Install into a dedicated empty global directory. Never commit the global directory, any instance's `.aaio/` folder (which holds keys, messages, logs, and runtime state), or the repo-root `.aaio-home-path` pointer. **Before recruiting inside an existing Git repository, add `.aaio/` to that repository's `.gitignore` first.** See [Deployment guide](DEPLOY.md).

---

## Everyday use

If you have an API key and want guided setup with `pi`, run `python3 setup.py` (see [`DEPLOY.md`](DEPLOY.md)). If you use another coding assistant to set it up for you, see [`docs/agent-setup.md`](docs/agent-setup.md). For manual setup from the repository root:

```bash
# 1. Once: initialize the global directory (config, root registry, scripts, lock pool),
#    check dependencies, and install entries into ~/.local/bin
python3 instance/init.py
export PATH="$HOME/.local/bin:$PATH"
#    Then edit <global dir>/config.toml if needed (default [config1] uses the pi adapter;
#    see adapters/pi/README.md or uncomment another CLI's block in config.toml).

# 2. Create an instance (creates <path>/.aaio/ and registers it)
recruit.py ~/work/my-project           # without entries on PATH: python3 instance/recruit.py ~/work/my-project

# 3. Send it a message (or use the observer UI)
echo "Have a look at this project" > ~/work/my-project/.aaio/inbox/0001.md

# 4. Start the watcher (no autostart at boot; start it yourself)
watch.py --daemon                      # resident scanner; for a custom --home pass <global dir>/registry.toml or set AAIO_HOME

# 5. Open the local observer UI
serve.py                               # http://127.0.0.1:8765 (without entries: python3 observer/ui/serve.py)
#    Backend only (no UI page): observer.py (or python3 observer/observer.py)
```

Key points:

- **One global directory** (default `~/.aaio-home`; override with `--home` or `AAIO_HOME`). When neither `--home` nor `AAIO_HOME` is set, `init.py` picks the first writable default location and records it in `.aaio-home-path` at the repository root. All commands (`init.py`, `recruit.py`, `watch.py`, `observer.py`, `serve.py`) must point to the same global directory.
- **Self-contained instances.** An instance's workspace is `<path>`, while its runtime files (scripts, inbox/outbox, notes, logs, and pointers) live in `<path>/.aaio/`. Normal messaging, waking, and turns run without the observer (optional background **Jobs** hosted by `serve.py` are the only exception).
- **Centralized adapter settings.** Model and CLI call settings live only in `<global dir>/config.toml` (copied once from the repo-root [`config.toml`](config.toml) template by `init.py`). They are never copied into instance directories or logs. See [`DEPLOY.md`](DEPLOY.md#1-install-the-global-directory-once) for full installation and configuration details.
- **External dependencies.** Requires Python >= 3.11 (`tomllib`) plus whichever coding CLI you choose:
  - `pi` (default adapter): `pi-coding-agent` (`npm install -g @earendil-works/pi-coding-agent`, Node.js 22.19.0+; a config block can also point `command` at a wrapper script).
  - `claude`: Claude Code (`npm install -g @anthropic-ai/claude-code`).
  - `codex`: OpenAI Codex CLI (`npm install -g @openai/codex`).
  - `agy`: Google Antigravity CLI (experimental).
  `init.py` only checks and reports missing dependencies; **nothing is installed automatically** (only the interactive `setup.py` wizard offers to install `pi`).
- **Installed entries.** `init.py` writes six wrappers (`init.py`, `recruit.py`, `uninstall.py`, `watch.py`, `observer.py`, `serve.py`) into `--bin` (default `~/.local/bin`), each running through `<global dir>/bin/python`.
- **No autostart on boot.** Starting and stopping `watch.py` is up to you; it does not start automatically after a reboot. To remove an installation, run `uninstall.py --purge` (asks for the full path, then deletes the global directory and this install's entries).

---

## Commands

Grouped by **who runs them and when**. Once `init.py` has placed entries in `--bin` (and that directory is on `PATH`), run them by name; otherwise run the repository script via `python3 <path>`.

### Installing, guided setup, and removing

| Command | What it does |
|---|---|
| `python3 setup.py [--home <dir>] [--bin <dir>] [--workspace <dir>] [--provider <id>] [--model <id>] [--port <port>] [--no-start] [--no-browser] [--skip-check]` | Interactive guided setup for `pi`: checks Python and `pi` (optionally installing `pi` with npm), configures an API key in `pi`, runs a test request, runs `init.py`, creates a first manager instance (`~/aaio-demo` by default), and starts `watch.py` and `serve.py`. Reuses an existing instance without switching its CLI or model. Repeats the test request unless you pass `--skip-check` |
| `python3 instance/init.py [--home <dir>] [--bin <entry dir>] [--check]` | Creates or refreshes the global directory (`config.toml`, `registry.toml`, `bin/python` interpreter link, `get_lock.py`, `watch.py`, `recruit.py`, `slots/`, `.aaio-install`), checks dependencies, and writes the six entries in `--bin`. Sets execute bits on installed scripts even after ZIP extraction. Re-running refreshes scripts without overwriting `config.toml`, `registry.toml`, or `slots/`; running via the installed `init.py` entry preserves `bin/python`, while running with another Python 3.11+ interpreter repoints `bin/python`. **Never edits repository source files** (automatic home selection writes the ignored `.aaio-home-path` pointer). `--check` only reports status |
| `python3 instance/uninstall.py [--home <dir>] [--bin <entry dir>] [--purge [--yes]]` | Removes what `init.py` installed. With `--purge`, prompts for the full global directory path (or skips the prompt with `--yes`), then deletes the entire global directory, removes `.aaio-home-path` if it points there, and removes this install's entries from `--bin`. Without `--purge`, removes only this install's entries from `--bin` and keeps the global directory (rerun `init.py` to reinstall). **Do not store projects inside the global directory**; instances outside it are never deleted |

### Day-to-day commands (for humans)

| Command | What it does |
|---|---|
| `watch.py [<root>] [--interval <seconds>] [--daemon \| --status \| --stop \| --stop-all \| --wake]` | Tree-wide watcher (also installed at `<global dir>/watch.py`). One process walks the entire registry tree from `<root>` and wakes instances in registries whose `scan = true`. Without `<root>`, uses `registry.toml` from `AAIO_HOME`, `.aaio-home-path`, or `~/.aaio-home`. Run `--daemon` to keep it resident (no autostart on boot); the **Watch** button in the observer sidebar runs `--daemon`/`--stop` for you. **Only one watcher per root registry** (a second instance is refused) |
| `watch.py [<root>] --stop-all` | **Halt everything**: stops `watch.py`, then interrupts every running turn across the tree (equivalent to `ops.py stop` per instance: active inbox batches get `budget: 0` and **do not resume automatically** when watch restarts). `--stop` only stops new wakes and lets running turns finish. For a normal machine shutdown you do not need `--stop-all`: an interrupted turn resumes in its conversation after reboot |
| `serve.py [--home <dir>] [--port <port>] [--page <file>]` | Starts the observer web UI at `http://127.0.0.1:8765` by default, serving `observer/ui/page.html` |
| `observer.py [--home <dir>] [--port <port>] [--page <file>]` | Starts the observer HTTP backend only; without `--page`, `/` returns a plain placeholder note |
| `recruit.py <path> [--role <manager\|worker\|chatbot>] [--group <group>] [--parent <name>] [--name <name>] [--description <text>] [--adapter <adapter>] [--config <block>] [--home <dir>]` | Creates an instance in `<path>/.aaio/` and registers it (also installed at `<global dir>/recruit.py`). Default role is `manager`; `--group` is required for `worker`. `--role chatbot` is for simpler/local models: the model sees no system instructions, inbox headers are stripped and timestamped (`Attachment: <path>` appended for attachments), messages are merged into one user turn, and replies stay in the conversation (view in the observer or `ops.py logs`). `--adapter` and `--config` **default to the parent's** (a top-level manager defaults to `pi` and a matching config block); missing or mismatched blocks fail immediately |
| `recruit.py --remove <path> [--force] [--home <dir>]` | Deregisters an instance from the `registry.toml` it belongs to. **Deletes only the registration entry; no files on disk are touched.** Refused while the instance is running or has unprocessed files in `inbox/` or `outbox/`, unless `--force` is passed |
| `recruit.py --upgrade <path> \| --all [--check] [--home <dir>]` | Updates deployed instance scripts (`runtime/`, `adapter/`, `roster.py`, `ops.py`, `jobs_client.py`) to the repository's current version, backing up replaced files under `local/upgrade-backup/`. Does not overwrite `IDENTITY.md`: if the template changed, writes `IDENTITY.md.new` and drops a `budget: 0` `UPGRADE.md` notice in `inbox/` for the model to merge. Leaves messages, docs, logs, pointers, and `registry.toml` untouched. Running instances are skipped and reported (exit code 1). `--all` upgrades the entire tree; `--check` previews changes without modifying files |
| `recruit.py --switch <path> [--adapter <adapter>] [--config <block>] [--check] [--home <dir>]` | Switches an existing instance's adapter and/or config block in place (supply at least one; `--check` previews). Refused while the instance is running. If changing `--adapter` without `--config`, selects a block automatically only when exactly one block is tagged for the target adapter. Keeps registration, identity, notes, inbox/outbox, and event history; the next wake starts a fresh CLI session. Unfinished tasks continue; explicitly halted ones do not restart |
| `<global dir>/get_lock.py --snapshot [--json] [global dir]` | Shows the global concurrency lock pool: which instance holds each lock (reconciled first) and which locks are reserved. Scripts use `--snapshot --json` as the authoritative check for whether an instance is currently running a turn |

### Inside instances (for models)

Deployed into each instance's `.aaio/` directory. **Run these scripts directly** (not via `python3 …`) so their shebang uses `<global dir>/bin/python`:

| Command | What it does |
|---|---|
| `./.aaio/roster.py [--json]` | Compact group status: one line per member (managers prefixed with `◆`) showing name, role, state, unread `inbox` count (and `budget: 0` count if any), and context tokens (`123k` when available). The last line ("for manager") shows watch status, group `scan`, and upper `scan`. Uses `get_lock.py` and `watch.fifo` rather than `/proc` so it remains accurate inside PID namespaces |
| `./.aaio/ops.py jobs '<command>' '<description>'` | Submits a long-running Bash command in the instance's workspace to the observer's background job runner (when **Jobs** is enabled in `serve.py`). Also supports `jobs list [--all] [-n <count>] [--json]`, `jobs status <job id>`, and `jobs stop <job id\|--all>` |
| `./.aaio/ops.py <stop \| fresh> [name] [--json]` | `stop` interrupts a running turn (yours if `name` is omitted, or a group member's): cancels the turn without retrying, sets `budget: 0` on current/queued inbox and outbox items, mutes `inbox/ERROR.md`, clears `local/hold`, and marks the instance `stopped`/`idle`. Inside a PID namespace, `stop` sends a request over `<global dir>/watch.fifo` and requires `watch.py` to be running (exits 1 otherwise). `fresh` marks the instance to start a new conversation on its next wake |
| `./.aaio/ops.py logs [name] [-n <turns>] [--raw] [--json]` | Prints the last few turns of an instance's **current conversation** (default 3): assistant text in full, with wakes, thinking, and tools folded to one line each (`--raw` expands everything). Startup keys in wake messages are always masked |
| `./.aaio/ops.py attention [one-line note] [--json]` | Flags this instance for the user in `<global dir>/attention/`; the observer highlights it in the **Instances** sidebar until the user clicks into it. Touches no instance files and wakes no one |
| `./.aaio/ops.py push <file> [one-line note] [--json]` | Copies a snapshot of `<file>` (max 20 MB) into `<global dir>/files/` so the user can view or download it in the observer's **Files** panel |
| Outbox header `attach: <path>` | Attaches a file (max 20 MB per file, one header line per attachment, workspace-relative or absolute) to an outgoing message; delivery copies it to the recipient's `inbox/files/<message name>/` and rewrites the header to that absolute path. Users can upload via **Attach files** in the observer composer (or drag-and-drop / paste) |
| `./.aaio/ops.py scan on\|off [--json]` | (Managers) Turns waking for this manager's own group on or off (off by default; same switch as the observer's manager rows) |
| `$(cat .aaio/local/home)/recruit.py <path> --role worker --group <my name>` | (Managers) Recruits a subordinate using the global directory entry recorded in `.aaio/local/home` |
| `./.aaio/runtime/run.py <instance>/.aaio` | Runs one runtime tick manually (decides whether to wake, invokes the adapter once if due, logs, delivers `outbox/`) |
| `./.aaio/adapter/run.py <instance>/.aaio` | Invokes only the adapter once (prints JSON event lines to stdout) |

### Tests and self-checks

| Command | What it does |
|---|---|
| `python3 dev/tests/regress.py [case …]` | End-to-end regression suite (49 cases using fake CLI stubs; no real API requests; `--help` lists all cases) |
| `python3 dev/adapters/contract/test_contract.py` | Event contract consistency check: verifies storage, readback, and observer rendering against `adapters/contract/events.json` |
| `python3 -m unittest discover -s dev/tests` | Unit test suite covering manager, runtime, adapters, observer, and setup (see [`dev/README.md`](dev/README.md)) |
| `python3 dev/observer/ui/run.py` | Observer frontend DOM and search self-tests (requires Node.js; uses temporary instances and stubs) |

---

### Environment knobs for testing and troubleshooting

All testing overrides start with `AAIO_TEST_` and are **unset by default** (normal production behavior). The regression suite uses them to run without external API calls. They must be visible to the process running the instance (either inline before `instance/runtime/run.py`, or in the environment where `watch.py` starts):

| Variable | Read by | Effect |
|---|---|---|
| `AAIO_TEST_RETRY_SECONDS=<seconds>` | `instance/runtime/run.py` | Duration in seconds of one step in the retry backoff table (`1 / 5 / 20 / 60 / 180`; default `60`, i.e. minutes). `0` disables waiting |
| `AAIO_TEST_NO_NAMESPACE=1` | `instance/runtime/run.py` | Starts the adapter directly without a Linux PID namespace. Useful for debugging namespace issues; interrupts/timeouts then fall back to process-group cleanup and may leave grandchildren behind |
| `AAIO_TEST_NO_POKE=1` | `instance/runtime/deliver.py`, `observer/observer_data.py` | Skips sending `SIGUSR1` to `watch.py` after message delivery so timing can be stepped manually |
| `AAIO_TEST_PI_CMD="<command>"` | `adapters/pi/run.py` | Replaces the `pi` command (regression points it at `adapters/pi/fake-pi.py`) |
| `AAIO_TEST_CLAUDE_CMD="<command>"` | `adapters/claude/run.py` | Replaces the `claude` command (regression points it at `adapters/claude/fake-claude.py`) |
| `AAIO_TEST_CODEX_CMD="<command>"` | `adapters/codex/run.py` | Replaces the `codex` command (regression points it at `adapters/codex/fake-codex.py`) |
| `AAIO_TEST_AGY_CMD="<command>"` | `adapters/agy/run.py` | Replaces the `agy` command (regression points it at `adapters/agy/fake-agy.py`) |

---

## How the system works

[Diagram: how a message wakes an instance](.github/README.md#how-a-message-wakes-an-instance)

### Instances: runtime + adapter

An instance is a workspace directory `<path>` paired with `<path>/.aaio/`. When you run `recruit.py`, it copies the instance runtime (`instance/runtime/run.py` and its helpers) into `.aaio/runtime/`, copies the selected adapter's files into `.aaio/adapter/` according to `adapters/<name>/MANIFEST.toml`, creates the runtime directories, writes pointers under `local/` (`home`, `manager`, `workdir`, `adapter`, `config`), and adds the instance to the appropriate `registry.toml`.

The model's **working directory is `<path>`**; all runtime gear (`IDENTITY.md`, `HANDOFF.md`, `inbox/`, `outbox/`, scripts, logs) stays inside `<path>/.aaio/`.

**Two execution layers:**
- **Runtime (`<instance>/runtime/run.py`)** runs once per tick: it checks whether the instance should wake, acquires a global concurrency lock, invokes `adapter/run.py` once, writes emitted contract events to SQLite (`local/events.db`), delivers `outbox/`, and writes runtime state.

| Tick state | Runtime action |
|---|---|
| `inbox/` has waking messages (new, or an unfinished batch whose retry time is due) | Writes a `user_message` wake event and invokes the adapter once |
| Previous tick was killed mid-turn (`local/inflight` exists) | Calls the adapter again without resending the wake message |
| Previous tick ended in a retryable `error` | Retries on schedule per the backoff table; stalls when retries are exhausted |
| Empty inbox, `budget: 0` only, on hold, or not due yet | Records state and exits |

The runtime never calls a model or runs agent tools itself, and it is the **only writer** of `local/events.db`, `inbox/ERROR.md`, and `STALLED.md`. Every event printed by an adapter is validated against `adapters/contract/events.json` before being written.

- **Real-time delivery and persistent budgets:** While an adapter turn is running, the runtime checks `outbox/` every 2 seconds and delivers finished messages (files unchanged for 3 seconds) immediately, plus once at the start and end of each tick. Message balances live in `local/budget.db`: incoming messages raise the balance to the larger value, and each sent message costs 1 (minimum 0). Outgoing `budget:` headers can only lower the value.
- **Adapter (`<instance>/adapter/run.py`)** wraps a single coding CLI (`pi`, `claude`, `codex`, or `agy`). The CLI owns its model loop, session history, and built-in tools; the adapter receives the wake text on stdin, reads the instance's block from `<global dir>/config.toml`, launches one CLI turn, and streams contract events to stdout.
- **Adding an adapter:** Create `adapters/<name>/` with `run.py` and `MANIFEST.toml`, and add a block tagged `adapter = "<name>"` in `config.toml`. Read section 5 of [`adapters/INTERFACE.md`](adapters/INTERFACE.md) for all requirements an adapter must satisfy.
- **Groups and addressing:** A **manager** has its own `registry.toml` listing its **workers** (and optionally sub-managers). One `watch.py` process walks the entire tree from the root registry and wakes instances in every registry with `scan = true` (group registries start `false`; a manager enables its group with `ops.py scan on`). Instance names are unique across the tree, so `to: <name>` reaches any instance directly; legacy path forms (`name/name`, `/name`, `..`, `.`) still work.

### Observer: local UI and HTTP backend

`observer.py` (and `serve.py`, which adds the built-in `observer/ui/page.html`) runs a small HTTP server bound strictly to `127.0.0.1`:

- **Reads disk state (no in-memory instance state):** Serves the instance tree, status, rendered conversation blocks, live streaming/tool previews, `inbox/` snapshots, context estimates, pushed files, and active background jobs (see [`observer/PROTOCOL.md`](observer/PROTOCOL.md)). `observer_data.py` imports read-evidence and budget helpers from `instance/runtime/` so UI read/budget views match runtime behavior. Because it holds no in-memory instance state, starting or stopping the observer never disrupts normal instance turns — the only exception is optional background **Jobs**, which are hosted by `serve.py` and stopped when `serve.py` exits.
- **User actions:** Writing a message in the composer drops a file into the target instance's `inbox/` (keeping a copy in `<global dir>/observer/sent.jsonl` for display) and sends `SIGUSR1` to `watch.py` so it scans right away instead of waiting for the next poll interval (if `watch.py` is stopped or the group's `scan` is off, the message stays queued in `inbox/`). Other controls act on the user's behalf via management scripts or disk endpoints: start/stop **Watch**, toggle **Root** or group `scan`, **Stop** an instance (`ops.py stop`), trigger a new conversation (`ops.py fresh`), **Delete** or **Mark read** inbox items, switch config blocks (`recruit.py --switch`), **Attach files**, clear pushed **Files**, and toggle **Jobs**.

### Event contract

The shared conversation record is the event log (`local/events.db`, SQLite tables `sessions`, `events`, and `event_blobs`), with event payloads defined in [`adapters/contract/events.json`](adapters/contract/events.json) and documented in [`adapters/contract/README.md`](adapters/contract/README.md). The runtime (`instance/runtime/run.py`) is the only one that opens it on the instance side (adapters get the wake text on stdin); the observer opens it read-only to render conversation blocks.

### Background jobs

Built-in jobs run on the observer host outside the coding CLI’s sandbox. Only enable them for trusted work. Closing a browser tab does not revoke this permission.

The **Jobs** toggle in the left sidebar header of `serve.py` is off by default and independent of **Watch** and group `scan`. While **Jobs** is off, new background jobs are rejected; turning it off or stopping `serve.py` interrupts queued and running jobs (interrupted jobs are not restarted automatically). Active jobs appear as a badge on the instance row (hover for descriptions). Clicking **Stop** in the composer offers **Stop instance**, **Stop instance and jobs**, or **Cancel**. Submitting jobs does not spend an instance's message budget; when a job finishes on its own (even with a non-zero exit code), a receipt is delivered with `budget: 1`; an interrupted job delivers a notice with `budget: 0`.

---

## Directory layout

### Global directory (default `~/.aaio-home`)

- `config.toml` — Adapter/model call settings, organized into blocks (`[config1]`, `[config2]`, …). Installed once from the repo-root [`config.toml`](config.toml) template and never overwritten on re-init. Each block carries `adapter = "<name>"` so `recruit.py` can match and validate blocks; the runtime also reads optional `turn_timeout_minutes` (default `60`). Per-adapter keys:
  - `pi`: `model`, `thinking`, `command`, `extra_args`, `session_dir` (see [`adapters/pi/README.md`](adapters/pi/README.md))
  - `claude`: `model`, `permission_mode`, `config_dir` (see [`adapters/claude/README.md`](adapters/claude/README.md))
  - `codex`: `model`, `sandbox`, `reasoning_effort`, `profile`, `codex_home`, `quota_home`, `command`, `extra_args` (see [`adapters/codex/README.md`](adapters/codex/README.md))
  - `agy`: `model`, `effort`, `mode`, `permissions`, `sandbox`, `command`, `extra_args` (see [`adapters/agy/README.md`](adapters/agy/README.md))
- `registry.toml` — Root of the instance registry tree (`scan = true` by default).
- `bin/python` — Symlink to the `>= 3.11` Python interpreter chosen by `init.py`. All installed scripts and entries point to this symlink so switching interpreters only requires re-running `init.py`.
- `get_lock.py`, `watch.py`, `recruit.py` — Installed management scripts and global `recruit.py` entry (instances locate `recruit.py` via `.aaio/local/home`).
- `.aaio-install` — Install marker bound to this directory path (checked by `init.py` and `uninstall.py --purge`).
- `slots/` — Concurrency lock pool (`0.lock`…`6.lock`; add or remove `.lock` files to change concurrency). The last remaining lock is reserved for a group that currently holds no lock, so a single group can use at most `N - 1` locks at once (add one extra `.lock` file if a single group needs all `N`). `slots/reserved.toml` pins specific locks to a group or instance (`"6.lock" = "group:librarians"`, `"5.lock" = "instance:main-researcher"`; prefix required; never overwritten by `init.py`).
- Runtime files created as needed: `locks.state`, `watch.pid`, `watch.fifo`, `watch.log`, `observer/sent.jsonl`, `attention/`, `files/`.

### Instance directory (`<workspace>/.aaio/`)

- `runtime/` — Instance runtime scripts from `instance/runtime/` (`run.py`, `deliver.py`, `inbox_read_evidence.py`, `budget_ledger.py`).
- `adapter/` — Adapter files listed in `adapters/<name>/MANIFEST.toml` (`run.py`, plus e.g. `codex_quota.py` for `codex`).
- Top-level files: `IDENTITY.md` (created from `instance/runtime/IDENTITY.<role>.md` for `manager`, `worker`, or `chatbot`), `HANDOFF.md` (empty progress note created by `recruit.py`), `roster.py`, `ops.py`, `jobs_client.py`, plus `registry.toml` for managers.
- `local/` — Pointers (`home`, `manager`, `workdir`, `adapter`, `config`; `role` for chatbots), `session`, `lock`, `budget.db`, `status.json`, `events.db`, and transient state such as `fresh`, `inflight`, `hold`, `quota.json`, `adapter-switch`, and `upgrade-backup/`.
- Runtime directories: `inbox/` (with `read/` and `files/`), `outbox/`, `sent/`, `running/`, `blobs/`.

---

## Documentation

- [`DEPLOY.md`](DEPLOY.md) — Step-by-step deployment walkthrough: installation, config blocks, groups, switching tools, upgrading, and removal.
- [`docs/agent-setup.md`](docs/agent-setup.md) — Guide for letting an AI coding assistant install and verify your first instance.
- [`adapters/INTERFACE.md`](adapters/INTERFACE.md) — Contract for connecting a new coding CLI as an adapter; per-adapter details in `adapters/{pi,claude,codex,agy}/README.md`.
- [`adapters/contract/README.md`](adapters/contract/README.md) & [`adapters/contract/events.json`](adapters/contract/events.json) — Event schema and storage/rendering rules.
- [`observer/PROTOCOL.md`](observer/PROTOCOL.md) — Observer HTTP API specification; [`observer/ui/README.md`](observer/ui/README.md) — frontend overview; [`observer/ui/termux.md`](observer/ui/termux.md) — viewing the observer from a phone over Tailscale + SSH tunnel.
- [`dev/README.md`](dev/README.md) — Running the test suites and optional official-CLI smoke tests.
- Script docstrings at the top of each `.py` file — exact options, defaults, and limits.

## License

AAIO is licensed under the [Apache License 2.0](LICENSE). The coding CLIs are installed separately and have their own licenses.
