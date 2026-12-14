# AAIO

*Agent · Adapter · Instance · Observer*

Plug in your coding **agents** with existing **adapters** or write your own.<br>
Group **instances** to delegate tasks and keep working across sessions.<br>
Track everyone’s progress in the **observer**.

## Three loose parts

- **Adapter.** Use Claude Code, Codex, `pi`, or experimental Antigravity, or [write an adapter](../adapters/INTERFACE.md) for another CLI. Switch agents without moving the workspace. The new CLI starts its own conversation.
- **Instance.** Each workspace keeps its notes, inbox and history in `.aaio/`. A manager can send tasks to workers and collect their replies. Scripts and CI can send tasks by writing files to the same inboxes.
- **Observer.** Open the web UI to inspect commands, send a follow-up or stop a run. Instances can exchange messages and wake each other even when the observer server is off.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../docs/images/architecture-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="../docs/images/architecture.png">
  <img alt="Three loose parts connected only by disk files and an event contract: Adapter plugs in coding CLIs, Instance holds workspace notes, inbox/outbox and logs in .aaio/, and optional Observer provides a local web UI." src="../docs/images/architecture.png">
</picture>

[Quickstart](#quickstart) · [Using the observer](#using-the-observer) · [Technical reference](../README.md) · [Deployment guide](../DEPLOY.md)

## How a message wakes an instance

**Sending a message puts a file in `.aaio/inbox/` — it doesn’t start a model.** One `watch.py` scans enabled registries and wakes only instances with unread work, a positive budget, and a free concurrency slot.

<details>
<summary><strong>See the 4-step wake flow and message format</strong></summary>

Suppose the `release` manager asks its `docs` worker to fix two broken links. With Watch running, here’s how the task reaches `docs`:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../docs/images/message-wake-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="../docs/images/message-wake.png">
  <img alt="Watch scans the registry tree. In the release group, tests has an empty inbox. Only docs has a task, so its runtime starts a CLI turn through the adapter." src="../docs/images/message-wake.png">
</picture>

1. **Deliver.** `release` writes a file with `to: docs` in its outbox. Its runtime looks up `docs` by name and delivers the file to `docs/.aaio/inbox/`. The observer and external scripts can write to that inbox directly.
2. **Scan.** One `watch.py` walks the tree of `registry.toml` files every 60 seconds by default. After delivering a task, the observer or the sending runtime asks Watch to scan right away (dashed arrow). A script can do the same with `watch.py --wake`.
3. **Check.** For each enabled group, Watch runs a small local check for every direct member. Both `tests` and `docs` get checked. With no work, `tests` exits without calling a model. The task for `docs` has a positive budget, so it can start when a slot is free.
4. **Run.** The adapter starts one turn in the configured coding CLI. The runtime records the reply in the event log. You can reopen the observer later to see it, or `docs` can send a message back to `release` through its own outbox.

**Delivered but not running?** Check [Watch and the recipient’s group switch](../docs/observer.md#start-and-select). **Root** controls `release` itself; the switch on the `release` row controls `docs`. Messages wait while their switch is off. A message with `budget: 0` is just a note and never triggers a wake on its own.

**Message file example** (`release/.aaio/outbox/fix-links.md`):

```text
to: docs
type: goal

Fix both broken links. Run the link checker again.
```

Delivery adds the sender and remaining budget. The recipient reads the file in its own `.aaio/inbox/` and can reply by writing a new file with `to: release`. The tree controls which instances get checked, not who may send to whom.

</details>

## Quickstart

> [!WARNING]
> **Trusted local use only.** Agents run shell commands, edit files, and use API credits or subscription quota without asking. A workspace is **not** a sandbox — start in an empty folder and use a separate account or container for untrusted work. The observer has no login: keep it on `127.0.0.1` and reach it remotely over SSH (see [Best practices](#best-practices)). Keep each agent's `.aaio/` folder out of Git.

Requires **Linux, WSL, or macOS** and **Python 3.11+**. The project is in testing; start in a new, empty workspace. Choose the path that fits you:

### 1. You already use an AI coding assistant

Copy this whole block into your assistant:

```text
Help me install AAIO. Follow this guide:
https://github.com/vanyoudoor/AAIO/blob/main/docs/agent-setup.md

If you already have the project folder, read docs/agent-setup.md there.
If you can't access either copy, ask me for the guide before proceeding.

Ask which coding CLI and model I want. Check for an existing installation.
Show me the plan and wait for my approval before making changes or spending money.
Create one instance in a new, empty folder. Verify it with one message
and show me the reply.
```

### 2. You have an API key but no coding CLI

On GitHub, choose **Code → Download ZIP** and extract it to a folder you plan to keep. Open a terminal in that folder and run:

```bash
python3 setup.py
```

The wizard checks Python and offers to install the lightweight `pi` CLI with npm (Node.js 22.19.0+). Choose a provider, enter your API key, and accept the suggested model or pick another. The wizard sends a small test request, saves the model block in `~/.aaio-home/config.toml`, creates `~/aaio-demo`, starts the watcher and observer, and opens the UI.

**Your first message:**

```text
What can you do, and how do I add a second instance?
```

### 3. Manual setup with an existing coding CLI

Sign in to your coding CLI first — using an API key, a local model, or an eligible subscription plan, whatever the CLI and its terms allow. From the repository root, initialize the global directory (`~/.aaio-home` by default):

```bash
python3 instance/init.py &&
export PATH="$HOME/.local/bin:$PATH"
```

Open `~/.aaio-home/config.toml` to enable or edit a block for your CLI and model (copied once from the repository’s [`config.toml`](../config.toml) template, with examples for `claude`, `codex`, `pi`, and `agy`). Then create an instance pointing at that block and start the watcher and observer:

```bash
# Match --adapter and --config to an enabled block in ~/.aaio-home/config.toml
# (for example: --adapter claude --config 3, --adapter codex --config 4, or --adapter pi --config 1)
recruit.py ~/aaio-demo --adapter claude --config 3 &&
watch.py --daemon &&
serve.py
```

Open <http://127.0.0.1:8765>. Leave `serve.py` running while you use the web UI. Closing your browser stops neither the observer nor the instances. Run `watch.py --stop` to pause new runs across the whole installation while active turns finish.

<details>
<summary>What does <code>~/.aaio-home/config.toml</code> look like?</summary>

All CLI and model presets live in one global file — instances only store a block name, so you can share settings across instances and switch blocks in place from the observer or with `recruit.py --switch`.

```toml
[config1]
adapter = "pi"
model = ""                 # empty = pi's default; or "provider/model-id"

[config3]
adapter = "claude"
model = ""                 # empty = Claude Code's default model
permission_mode = "bypassPermissions"

[config4]
adapter = "codex"
model = ""                 # empty = Codex CLI's default model
reasoning_effort = ""
```

See the full template in [`config.toml`](../config.toml) and all per-adapter options in the [Deployment guide](../DEPLOY.md#3-choosing-an-adapter-and-config-block-optional).

</details>

For custom paths, switching CLIs or blocks in place, adding workers, or uninstalling, see the [Deployment guide](../DEPLOY.md).

## Using the observer

**Check Watch first.** If the sidebar shows **▶ Watch**, click it to start automatic wakes. If it shows **Ⅱ Watch**, the watcher is already running. [See all 25 controls on one numbered screenshot](../docs/observer.md).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../docs/images/observer-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="../docs/images/observer.png">
  <img alt="The observer showing the instance tree on the left, an expanded build report and delegated task in the center, and a pending follow-up message above the composer" src="../docs/images/observer.png">
</picture>

*One screen, three things to check: who has work waiting (left), what a command returned (center), and whether your follow-up has been read (bottom). Shown with synthetic data.*

- **Select an instance** in the sidebar tree to view its conversation and inbox. On a phone, tap the people icon at the top left to open the tree.
- **Inspect a run.** Expand **Wake** to see the messages that started it, and expand any tool call to inspect the command and its output.
- **Follow a message.** New messages start as **Unread**. Once the instance reads a message, it stays in the inbox as **Read** until the run finishes normally, then moves to the archive.
- **Step in.** Send a follow-up, attach files, switch `config.toml` blocks, or stop the current run from the composer. The folder icon in the top bar opens files instances have shared with you.

<details>
<summary>View the observer on a phone</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../docs/images/mobile-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="../docs/images/mobile.png">
  <img width="320" alt="The same conversation on a phone, with a pending follow-up above the composer" src="../docs/images/mobile.png">
</picture>

</details>

## Best practices

### Example team

Define one block per CLI and model in `~/.aaio-home/config.toml`, then give each instance the block that fits its role:

```text
manager                     (agy-neon      · talks to users and delegates work)
├── coordinator             (agy-hydrogen  · checks in regularly and flags stalls)
├── frontend                (claude-opus   · designs the UI and user flows)
│   └── frontend assistant  (claude-sonnet · builds and tests UI components)
├── backend                 (codex-astra   · designs APIs and implements services)
│   └── backend assistant   (codex-sol     · reproduces bugs and adds regression tests)
├── trial user              (pi-deepseek   · tries a fresh install and checks the docs)
├── trial user              (pi-qwen-local · tests workflows with a local model)
└── compute manager         (codex-sol     · queues long jobs and returns results)
```

### Working across sessions and machines

**Use it from all your devices.** Run the team on one always-on machine. Connect your devices with [Tailscale](https://tailscale.com) and open the observer through an SSH tunnel (`ssh -L 8765:127.0.0.1:8765 <host>`), without exposing the observer to the network.

**Add document discipline.** Each instance starts with `IDENTITY.md` and `HANDOFF.md`. Add `DECISION.md` for standing decisions and a few files for recurring work:

| File | What goes in it |
|---|---|
| `method.md` | How this instance works best: procedures and lessons worth keeping |
| `defect.md` | Problems found along the way that aren't fixed yet |
| `plans/<task>.md` | One plan per piece of work, archived when it's done |
| `HANDOFF.md` | Progress logged by day; earlier days move to an archive |

Start every document with a short header that says what it records and how to add to it. A new session then knows how to use the file without being told.

**Contain risky instances.** Use a separate account or container with limited permissions and mounts. Leave **Jobs** off for untrusted work: built-in jobs run on the observer host, outside the CLI sandbox.

## Notes and FAQ

<details>
<summary><strong>Which CLIs can I use?</strong></summary>

Claude Code, Codex, `pi`, and experimental Antigravity are supported out of the box. AAIO ships adapters, not the CLIs themselves. Define reusable CLI and model blocks in one global [`config.toml`](../config.toml) (`~/.aaio-home/config.toml`), and switch an instance between them without moving its workspace (the new CLI starts a fresh conversation). To add another CLI, see [adapters/INTERFACE.md](../adapters/INTERFACE.md).

</details>

<details>
<summary><strong>Can I use a subscription plan, API keys, or local models?</strong></summary>

AAIO never reads, stores, or proxies your sign-in — it runs each unmodified coding CLI through its own non-interactive command (`claude -p`, `codex exec`, `agy -p`, `pi -p`) using whatever login that CLI uses (API key, local model, or subscription). For `claude`, `codex`, and `agy`, the observer also displays usage windows and pauses automatically when a rate limit is hit.

**Check your provider’s terms first:** policies on using consumer or team subscriptions for headless, automated, or third-party-orchestrated runs vary by vendor and change over time, and providers generally restrict reusing subscription logins inside third-party CLIs or proxies. Use API keys or local models wherever your provider requires them for unattended workflows.

</details>

<details>
<summary><strong>Can I use skills, MCP servers, hooks, or <code>CLAUDE.md</code> / <code>AGENTS.md</code>?</strong></summary>

Yes — in two ways:

- **Through your CLI as usual.** AAIO runs the real CLI inside the instance’s workspace directory, so that CLI’s own skills, MCP servers, hooks, and instruction files (`CLAUDE.md`, `AGENTS.md`, etc.) keep working. You can also vary flags or profiles per block in `~/.aaio-home/config.toml` (`extra_args`, `config_dir`, `codex_home`, `profile`, or a wrapper `command`).
- **In instance documents.** You can also write reusable procedures or skills as Markdown files in `.aaio/` and list them in `IDENTITY.md` section 3. Document-based skills are tool-agnostic and survive switching an instance from one CLI to another.

</details>

<details>
<summary><strong>How does AAIO prevent runaway loops or burning through quota?</strong></summary>

Several built-in guardrails bound unattended runs:

- **Message budget.** Every message carries a `budget` (default `1` if omitted); each message an instance sends spends `1` from its balance. A `budget: 0` message is still delivered as a note, but never wakes a turn on its own.
- **Turn timeout.** Each turn has a hard time limit (`turn_timeout_minutes`, default `60` in `config.toml`). On timeout, the runtime terminates the subprocess tree (via a Linux PID namespace when `unshare` is available).
- **Concurrency slots.** The global `slots/` directory caps how many instances run at once, and reserves the last free slot so one busy group cannot starve others.
- **Immediate stop.** Stop a single instance from the observer, pause new wakes with `watch.py --stop`, or halt all active turns with `watch.py --stop-all`.

</details>

<details>
<summary><strong>Why don’t unattended turns stall on approval prompts? Can I tighten permissions?</strong></summary>

Interactive approval prompts would block headless turns indefinitely, so the default template blocks in [`config.toml`](../config.toml) configure unattended execution (for example `permission_mode = "bypassPermissions"` for `claude`, `danger-full-access` for `codex`, and skipping permission prompts for `agy`; `pi` has no built-in approval prompt).

You can tighten settings per block in `~/.aaio-home/config.toml` — such as `sandbox = "workspace-write"` or `"read-only"` for `codex`, `sandbox = true` for `agy`, or a wrapper `command` that runs the CLI inside a container. For untrusted work, always use a separate OS account or container.

</details>

<details>
<summary><strong>Is this an agent framework?</strong></summary>

No. AAIO does not implement a model loop. It gives existing coding CLIs a place to live (workspace, inbox, notes, logs) and a way to work together asynchronously.

</details>

<details>
<summary><strong>Why files instead of a server or a queue?</strong></summary>

Files work with every tool, survive restarts, and are easy to inspect, back up, sync, or bridge from scripts and CI.

</details>

<details>
<summary><strong>Do I need the observer?</strong></summary>

No. Regular messaging, waking, and turns run without it — you can drop message files into `.aaio/inbox/` and manage instances from the command line. To allow built-in background jobs, explicitly enable **Jobs** in the observer. Turning **Jobs** off or stopping `serve.py` interrupts those jobs. Closing a browser tab does not.

</details>

<details>
<summary><strong>Does it start on boot?</strong></summary>

No. You start `watch.py` yourself. Use `watch.py --daemon` to keep it running in the background, and `watch.py --wake` to ask a running watcher to scan immediately.

</details>

<details>
<summary><strong>What does it cost?</strong></summary>

AAIO itself is free; you pay whatever your chosen CLI’s API provider or eligible subscription charges. Runs can make multiple model requests, and instances can wake each other, so keep message budgets modest and watch the first runs.

</details>

<details>
<summary><strong>Does it work on Windows?</strong></summary>

Not on native Windows — AAIO relies on POSIX process management, file locks, signals, and a named pipe (`watch.fifo`). On Windows, run it inside **WSL** and keep the global directory (`~/.aaio-home`) on the Linux filesystem rather than a `/mnt/c` Windows mount.

</details>

<details>
<summary><strong>Can I move the repository folder?</strong></summary>

The installed commands point back to it. After moving the cloned or extracted folder, run `python3 instance/init.py` again from the new location with the original installation options.

</details>

## License

Copyright © 2026 [vanyoudoor](https://github.com/vanyoudoor)

AAIO is licensed under the [Apache License 2.0](../LICENSE). The coding CLIs are installed separately and have their own licenses.
