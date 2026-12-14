# Observer guide

**1 · Watch comes first.** If you see **▶ Watch** as in the screenshot, click it to start the watcher. If you see **Ⅱ Watch**, it is already running. Opening the observer alone does not start it. While Watch is off, messages can arrive but cannot wake an instance.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/observer-guide-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="images/observer-guide.png">
  <img alt="Observer with 25 numbered controls. The orange 1 points to the paused Watch button beside Root On. The release instance has one unread message." src="images/observer-guide.png">
</picture>

Full size: [Light](images/observer-guide.png) / [Dark](images/observer-guide-dark.png) · [Start and select](#start-and-select) · [Toolbar](#toolbar) · [Read a turn](#read-a-turn) · [Messages](#messages) · [Session and controls](#session-and-controls)

## Start and select

| # | Control | What it does |
|---|---|---|
| 1 | **Watch** | Starts automatic wakes across the installation. Starting it can pick up waiting messages in **any enabled group**. Pausing it prevents new wakes but lets active turns finish. Closing the browser does not pause it. |
| 2 | **Root On / Off** | Controls wakes for top-level instances like `release`. This is not a master switch for the whole tree. |
| 3 | **Group On / Off** | On a manager’s row, controls its direct children, **not the manager itself**. Here, `release` has its group **On**, so `docs` can wake when Watch runs. The adjacent arrows only fold the list. |
| 4 | **Jobs** | Leave off for normal messages. Enables background commands on the observer host, outside the CLI sandbox. Turning Jobs off or stopping `serve.py` interrupts these jobs. Closing a tab does not. |
| 5 | **Instance tree** | Select a row to see that instance’s conversation and inbox. Indentation shows who manages whom. The badge counts inbox items. **Recent** takes you back to a previous selection. |

**Try it on this example:** To wake `release`, check **1 + 2**. To wake `docs`, check **1** and the **3** switch on the `release` row. Select the recipient at **5**, type at **16**, keep **22** above zero and press **25**. Look for **11** and then **13**.

[How a message wakes an instance](../.github/README.md#how-a-message-wakes-an-instance) — follow a task from the `release` outbox to the `docs` inbox and see when the CLI starts.

## Toolbar

| # | Control | What it does |
|---|---|---|
| 6 | **Instances** | Show or hide the sidebar. On a phone, tap this people icon to find Watch and select an instance. |
| 7 | **Files** | Open files that instances have shared with you. To send a file in the other direction, use **24**. |
| 8 | **Search** | Type a query. Click **Events here** to search instance names, events or just replies, here or across current conversations. Use ↑ and ↓ to move between matches. |
| 9 | **Fold** | Choose whether to collapse thinking, tool calls and wake details by default. |
| 10 | **Follow latest** | Jump to the newest event and follow new output. Scroll up to read earlier events without following. |

## Read a turn

| # | Area | What to look for |
|---|---|---|
| 11 | **Wake** | Expand the divider to see which messages started the turn. Click a message to read its original text. |
| 12 | **Tool call** | Expand a tool row to inspect the command and its result. Here the command succeeded, but the report still lists **two broken links**. |
| 13 | **Reply** | Read what the instance decided. Here it is holding the release. The number and time on the right identify the event, not a new message in the inbox. |

## Messages

| # | Area | What it does |
|---|---|---|
| 14 | **Inbox** | Click a message to read it. Click its **Unread** or **Read** badge for actions such as marking it read or deleting it. Read messages normally move to the archive when the turn finishes. |
| 15 | **Sent · Unread** | Shows follow-ups you sent through the observer that the instance has not read yet. Here the request for release notes is still waiting. Disappearing from this strip does not mean the task is finished. |
| 16 | **Message** | Check the recipient in the placeholder before typing. Enter adds a line; Ctrl+Enter or ⌘+Enter sends. |

## Session and controls

| # | Control | What it does |
|---|---|---|
| 17 | **0m ago** | Time since the last activity. Hover for details about when the conversation expires. |
| 18 | **tokens** | Cumulative token usage in this conversation. Click for usage and quota details where available. |
| 19 | **context** | Estimated context size, not cumulative usage. Hover for a breakdown. Click and confirm to start a fresh conversation **on the next wake**, without interrupting the current turn. |
| 20 | **session** | Identifies the current conversation. Hover for the full ID and workspace path. |
| 21 | **config1** | Change the selected instance’s configuration when it is not running. The next wake starts a new CLI session; workspace files and notes stay in place. |
| 22 | **budget** | Message budget, not money or tokens. Use a positive number for a task. **0** delivers a note without triggering a wake. Each message the instance sends spends one unit of its balance. |
| 23 | **Stop** | Interrupt the selected instance. Choose whether to stop its background jobs too. Unlike pausing Watch, this cancels the turn; send a new instruction to resume. |
| 24 | **Attach** | Add files to the outgoing message. You can also drop or paste them into the composer. |
| 25 | **Send** | Send the message and attachments to the selected instance. Check **15** to see if it is still unread, **11** for a new turn and **13** for the answer. |

[Back to Quickstart](../.github/README.md#quickstart) · [Deployment guide](../DEPLOY.md) · [Observer technical reference](../observer/ui/README.md)
