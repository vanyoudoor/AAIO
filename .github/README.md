# AAIO

*Agent · Adapter · Instance · Observer*

Plug in your coding **agents** with existing **adapters** or write your own.<br>
Group **instances** to delegate tasks and keep working across sessions.<br>
Track everyone’s progress in the **observer**.

## Three loose parts

- **Adapter.** Use `pi`, Claude Code, Codex or experimental Antigravity, or [write an adapter](../adapters/INTERFACE.md) for another CLI. Switch agents without moving the workspace. The new CLI starts its own conversation.
- **Instance.** Each workspace keeps its notes, inbox and history in `.aaio/`. A manager can send tasks to workers and collect their replies. Scripts and CI can send tasks by writing files to the same inboxes.
- **Observer.** Open the web UI to inspect commands, send a follow-up or stop a run. Instances can exchange messages and wake each other even when the observer server is off.

[Quickstart](#quickstart) · [Using the observer](#using-the-observer) · [Technical reference](../README.md) · [Deployment guide](../DEPLOY.md)

## How a message wakes an instance

**Sending a message puts a file in an inbox. It doesn’t start a model.** Suppose the `release` manager asks its `docs` worker to fix two broken links. With Watch running, here’s how the task reaches `docs`.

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

<details>
<summary>What does the message file look like?</summary>

In the `release` workspace, the instance writes `.aaio/outbox/fix-links.md`:

```text
to: docs
type: goal

Fix both broken links. Run the link checker again.
```

Delivery adds the sender and remaining budget. The recipient reads the file in its own `.aaio/inbox/` and can reply by writing a new file with `to: release`. The tree controls which instances get checked, not who may send to whom.

</details>

## Quickstart

> [!WARNING]
> **Trusted local use only.** Agents run shell commands, edit files, and spend API credits without asking. A workspace is **not** a sandbox — start in an empty folder and use a separate account or container for untrusted work. The observer has no login: keep it on `127.0.0.1` and reach it remotely over SSH (see [Best practices](#best-practices)). Keep each agent's `.aaio/` folder out of Git.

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

The wizard checks Python and offers to install the official `pi` CLI with npm (Node.js 22.19.0+). Choose a provider, enter your API key, and accept the suggested model or pick another. The wizard sends a small test request, creates `~/aaio-demo`, starts the watcher and observer, and opens the UI.

**Your first message:**

```text
What can you do, and how do I add a second instance?
```

### 3. You already use `pi`

For a fresh installation with a working `pi` login, paste this block into a terminal at the repository root. If a step fails, the remaining commands won’t run.

```bash
python3 instance/init.py &&
export PATH="$HOME/.local/bin:$PATH" &&
recruit.py ~/aaio-demo &&
watch.py --daemon &&
serve.py
```

Open <http://127.0.0.1:8765>. Leave `serve.py` running while you use the web UI. Closing your browser stops neither the observer nor the instances. Run `watch.py --stop` to pause new runs across the whole installation while active turns finish.

For Claude Code, Codex, experimental Antigravity, custom paths, switching CLIs, or uninstalling, see the [Deployment guide](../DEPLOY.md).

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
- **Step in.** Send a follow-up, attach files, switch config blocks, or stop the current run from the composer. The folder icon in the top bar opens files instances have shared with you.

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

```text
manager                     (agy-neon)
├── coordinator             (agy-hydrogen)
├── frontend                (claude-opus)
│   └── frontend assistant  (claude-sonnet)
├── backend                 (codex-astra)
│   └── backend assistant   (codex-sol)
├── trial user              (pi-deepseek)
├── trial user              (pi-qwen-local)
└── compute manager         (codex-sol)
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

**Which CLIs can I use?** `pi` is the default. Claude Code and Codex are also supported, and Antigravity support is experimental. AAIO ships adapters, not the CLIs themselves. To add another CLI, see [adapters/INTERFACE.md](../adapters/INTERFACE.md).

**Is this an agent framework?** No. AAIO does not implement a model loop. It gives existing coding CLIs a place to live (workspace, inbox, notes, logs) and a way to work together asynchronously.

**Why files instead of a server or a queue?** Files work with every tool, survive restarts, and are easy to inspect, back up, sync, or bridge from scripts and CI.

**Do I need the observer?** No. Regular messaging, waking, and turns run without it — you can drop message files into `.aaio/inbox/` and manage instances from the command line. To allow built-in background jobs, explicitly enable **Jobs** in the observer. Turning **Jobs** off or stopping `serve.py` interrupts those jobs. Closing a browser tab does not.

**Does it start on boot?** No. You start `watch.py` yourself. Use `watch.py --daemon` to keep it running in the background, and `watch.py --wake` to ask a running watcher to scan immediately.

**What does it cost?** Whatever your chosen CLI and model provider charge. Runs can make multiple model requests, and instances can wake each other, so keep message budgets modest and watch the first runs.

**Can I move the repository folder?** The installed commands point back to it. After moving the cloned or extracted folder, run `python3 instance/init.py` again from the new location with the original installation options.

## License

Copyright © 2026 [vanyoudoor](https://github.com/vanyoudoor)

AAIO is licensed under the [Apache License 2.0](../LICENSE). The coding CLIs are installed separately and have their own licenses.
