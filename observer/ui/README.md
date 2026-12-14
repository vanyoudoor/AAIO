# Observer web UI (`observer/ui/`)

The browser front end for AAIO's **observing and operating** layer. It follows the HTTP contract in [`../PROTOCOL.md`](../PROTOCOL.md): **one self-contained HTML file with inline CSS/JS, no frontend framework, no direct disk reads, and no duplicated state computation**.

| File | Purpose |
|---|---|
| `page.html` | Single-file web UI (inline CSS/JS). Reload the browser after editing—the backend reads it fresh on every `GET /` |
| `serve.py` | Launches the observer HTTP backend (`../observer.py`) with `page.html` as the default `--page` and attaches the optional background **Jobs** executor |
| `termux.md` | Remote/mobile viewing notes (e.g. Tailscale + SSH tunnel) |
| `../../dev/observer/ui/selftest.mjs` | Headless DOM self-test for `page.html` (paired with `searchtest.mjs` and driven by `../../dev/observer/ui/run.py`) |
| `README.md` | This file |

## Running the UI

```bash
# From the repository root, with Python 3.11+

python3 observer/ui/serve.py --home ~/.aaio-home     # default: http://127.0.0.1:8765/
# Or, to test in an isolated temporary directory without touching real instances:
#   trial=$(mktemp -d /tmp/observer.XXXXXXXX) || exit 1
#   python3 instance/init.py --home "$trial/home" --bin "$trial/bin"
#   python3 instance/recruit.py "$trial/demo" --home "$trial/home"
#   python3 observer/ui/serve.py --home "$trial/home" --port 0  # use the printed URL
```

Once `init.py` installs entries into `--bin`, you can run `serve.py` directly. Open `http://127.0.0.1:8765/` in a browser—the server binds only to `127.0.0.1` with no authentication. For phone or remote viewing over an SSH tunnel, see [`termux.md`](termux.md).

## Main API endpoints used (full contract in [`../PROTOCOL.md`](../PROTOCOL.md))

| Endpoint | Used for |
|---|---|
| `GET /api/tree` | Left-column **Instances** list, status dots, active **Jobs** badges, attention flags, and **Files** counter (polled every second) |
| `GET /api/instance/<name>/events?after=<seq>` | Incremental event stream (clears and redraws when `session` changes) |
| `GET /api/instance/<name>/preview` | Unsaved live output below the event stream (`Generating · live`, `Main reply · waiting for Claude`, `Tool running · live`) |
| `GET /api/instance/<name>/inbox` | Lower-left inbox panel and the `Sent · Unread` strip |
| `GET /api/instance/<name>/context` | `context` button value and hover breakdown |
| `GET /api/instance/<name>/file?name=<file name>` | Full original message (with headers intact) in the file overlay |
| `GET /api/instance/<name>/quota` | Usage & quota popover when clicking `tokens` |
| `POST /api/instance/<name>/send` | Composer send action (optimistically echoes `message` and nudges `watch.py`) |
| `POST /api/instance/<name>/upload`, `GET .../uploads`, `POST .../uploads/<id>/delete`, `GET .../attachment` | Staging, previewing, withdrawing, and viewing message attachments |
| `POST /api/instance/<name>/inbox/action` | `Delete` / `Mark read` dialog on inbox items |
| `POST /api/instance/<name>/stop` & `.../fresh` | `Stop` dialog (`Stop instance` / `Stop instance and jobs` / `Cancel`) and `context` click confirmation (`ops.py fresh`) |
| `POST /api/instance/<name>/switch` & `GET /api/recruit/options` | Config switcher menu when clicking the config button |
| `POST /api/instance/<name>/seen` | Clears an instance's attention flag when the user clicks into it |
| `GET /api/files`, `GET /api/files/<id>`, `GET /api/files/<id>/raw`, `POST .../delete`, `POST /api/files/delete-all` | **Files** panel (pushed files + image zoom/pan/minimap overlay) |
| `GET /api/registries` & `POST /api/registry/scan` | **Root** toggle, per-manager `scan` toggles, and **Watch** state |
| `POST /api/watch/start` & `POST /api/watch/stop` | **Watch** button in the sidebar header |
| `POST /api/jobs/start` & `POST /api/jobs/stop` | **Jobs** toggle in the sidebar header (only visible when served by `serve.py`) |

## Page layout and behavior

```text
┌ [Instances] [Files] Observer ~/.aaio-home [Search…] [Scope] ↑↓ [Fold] [Follow] ┐
├──────────────────────────┬─────────────────────────────────────────────────────────┤
│ Recent                   │ ──────────  Wake · #1 · 14:21:17  ──────────            │
│  ● managerA              │ ┌ ▸ [bash] look at the first one              ✓  #2 ┐  │
│  ● workerA1              │ └───────────────────────────────────────────────────┘  │
│ Instances (7) [Jobs][Root][Watch]                                                  │
│  ● managerA      inbox 2 │ ┌ Let me read both files first.                  #2 ┐  │
│    app           [on] ▾  │ └───────────────────────────────────────────────────┘  │
│   ● workerA1     inbox 0 │ Sent · Unread (1)                                       │
│    worker1               │ Generating · live   (only when preview kind != null)    │
│ ──────────────────────── │ ┌ [ Message "managerA" (Ctrl+Enter to send)          ] ┐│
│ inbox (2) · archived 1   │ │ [12m ago][tokens 3.2k][context 1.2k][session …][cfg] ││
│  20261010-user.md Unread │ │                [budget 6] [Stop] [Attach] [Send]     ││
│  From You, budget 6, 42B │ └──────────────────────────────────────────────────────┘│
└──────────────────────────┴─────────────────────────────────────────────────────────┘
```

- **Top bar toggles (`Instances` / `Files`)**: switch or toggle the left sidebar between the **Instances** tree and the **Files** panel (files pushed via `ops.py push`); both never open simultaneously, and a notification dot lights when a newer pushed file arrives.
- **Recent** (top of the **Instances** sidebar): up to 3 recently clicked instances, newest first, stored in browser `localStorage`; hidden when empty and pruned automatically when instances are removed.
- **Instances tree**: rendered in `/api/tree` order, indented by `depth`. Each row shows the state dot, instance name, state label, `Jobs N` badge (when background jobs are active, with descriptions on hover), `inbox N` badge, and—for managers—their group `scan` toggle and collapse triangle. The second line shows the workspace directory basename (`workspace`, present even for newly recruited `unknown` instances), with the full path on hover. Active `request` / `tool` dots use a static glow ring rather than a blinking animation.
- **Sidebar controls (`Jobs`, `Root`, `Watch`)**:
  - **Jobs**: enables or disables `serve.py`'s background job executor (see [Background Jobs vs. regular turns](#background-jobs-vs-regular-turns)).
  - **Root** (`Root On` / `Root Off`): toggles `scan` on the root registry (per-manager switches toggle subordinate registries; no toast on success, toast only on error).
  - **Watch**: starts or pauses `watch.py` globally (asks for confirmation before pausing; active turns still finish).
- **Wakes as dividers**: each wake renders as a centered divider (`Wake · #seq · time`), folded by default. Clicking expands the wake prompt sentence and the list of inbox file pills (with source and budget); clicking a file pill opens the full-text overlay.
- **Tool units**: each `tool_use` and its matching `tool_result` combine into a single foldable unit (`▸ [tool] summary`, marked `✓` or `✗ error` on the right; expanded into command + result). Matched `tool_result` events do not create standalone cards.
- **Ordinary event cards**: two-column layout with body on the left (text blocks do not fold; Markdown rendering can be toggled to raw globally or per block) and `#seq` + 24-hour timestamp on the right (`user-select: none` so drag-selecting copies only body text).
- **Fold menu**: floating menu with three toggles—**Thinking**, **Tools**, and **Wake**—persisting across instance switches (all three default to folded).
- **File overlay**: clicking any file pill in a wake or any item in the inbox panel fetches `/api/instance/<name>/file` and displays the **full original** (headers included) in a scrollable dialog. Clicking an image in **Files** or attachments opens the image viewer with zoom (`-` / `100%` / `+` / `Fit` / `1:1`), drag pan, and minimap. Close with `×`, `Esc`, or clicking the mask outside.
- **Sent · Unread strip**: below the event stream, shows only messages sent via the observer (`kind: user`, `state: unread`) plus optimistic echoes right after `send`. Disappears automatically once read evidence exists or the file is archived. Peer, backlog, and error messages are not duplicated here.
- **Inbox panel** (lower half of the **Instances** sidebar): lists every file currently on disk in `inbox/`, showing header `inbox (N) · archived M` (or `Inbox is empty.`). Each item has an `Unread` / `Read` button that opens the `Message` dialog (`Delete`, `Mark read`, `Cancel`); clicking the item itself opens the full-text overlay.
- **Live preview**: shown beneath the unread strip with a dashed border whenever `/preview` returns a non-null `kind` (`Generating · live`, `Main reply · waiting for Claude`, or `Tool running · live`), and hidden automatically once committed to the event log.
- **Composer and bottom button row**:
  - Text area: `Enter` inserts a newline, `Ctrl+Enter` / `⌘+Enter` sends (IME-safe). On failure, shows the error toast and preserves the text.
  - Info buttons (up to 5: `<N>m ago`, `tokens`, `context`, `session` [hidden on ≤350px screens], and active `config` block): click `tokens` for usage & quota, click `context` (with confirmation) to run `ops.py fresh` for the next wake, click `config` to switch config blocks via `POST /switch`. Hovering shows activity TTL countdown, context breakdown, full session ID, and workspace path.
  - Action controls: `budget` input, `Stop` button, `Attach files` button (also supports drag-and-drop and clipboard paste), and `Send`. All wrap right-aligned in one shared flex flow with `Send` always rightmost.
- **Responsive and themed**: follows the system light/dark theme; on narrow screens (≤900px) the top bar wraps and the sidebar overlays the conversation pane.

## Background Jobs vs. regular turns

AAIO strictly separates normal instance turns from optional background **Jobs**:

- **Regular turns** run inside the configured coding CLI and are managed by `watch.py` and `instance/runtime/run.py`. They do **not** need `serve.py` or a browser tab open.
- **Built-in Jobs** (`./.aaio/ops.py jobs '<cmd>' '<desc>'`) execute outside the CLI sandbox on the host via `serve.py`'s executor:
  - **Explicit opt-in**: disabled by default; turn them on with the **Jobs** button in the left sidebar header (`Instances` pane, to the left of `Root` and `Watch`).
  - **Lifecycle**: closing a browser tab does **not** interrupt running jobs, because the executor lives in `serve.py`. Turning **Jobs** off—or stopping `serve.py`—stops accepting new jobs and interrupts all active ones.
  - **Per-instance indicator and stop dialog**: active jobs show as a `Jobs N` badge on the instance's sidebar row (hover for job descriptions). Clicking **Stop** in the composer opens **Stop this instance?** with three choices: **Stop instance**, **Stop instance and jobs**, or **Cancel**.

## How tool calls and results are paired

Adapters emit `tool_use` blocks with an `id` and `tool_result` events with a matching `tool_use_id` per [`../../adapters/contract/events.json`](../../adapters/contract/events.json); `instance/runtime/run.py` validates and stores them in `local/events.db`, and `observer/observer_data.py` (`render_event`) passes `call_id` and `tool_use_id` through unchanged.

In `page.html`, each rendered `tool_use` queues its `call_id`, and each incoming `tool_result` matches its unit by `tool_use_id` (`takeToolUnit`)—never relying on arrival order—so concurrent or out-of-order results stay paired accurately:

- If a `tool_result`'s `tool_use_id` matches no queued call (e.g. an incremental fetch missing the call), it renders as its own card rather than being forced into an unrelated tool unit.
- Only legacy blocks lacking `tool_use_id` altogether fall back to the earliest open tool unit.
- Each new `assistant_message` clears any unclosed tool calls from earlier messages so stale calls never collide with later results.

## Does a wake enter the model's context?

**Yes—the wake sentence and filenames do, while inbox file bodies do not.**

- In [`../../adapters/contract/events.json`](../../adapters/contract/events.json), `user_message` has `to_model: true`.
- Every adapter passes the wake text to its CLI as that turn's prompt, so the model sees it as a user prompt.
- Only filenames live in `payload["files"]`; the model reads the actual message files from `.aaio/inbox/` itself.

The UI draws wakes as horizontal dividers so they remain visually distinct from human replies and assistant output.

## Polling, cursors, and race handling

- **1-second polling**: fetches `/api/tree` in full, `/events?after=<last_seq>` incrementally, and `/preview`, `/inbox`, and `/context` concurrently. Overlapping ticks are skipped so slow responses never pile up.
- **Switching instances**: increments a request generation counter (`gen`) so any in-flight response for the previous instance is discarded cleanly; resets `after = 0`, tool pairing state, preview, inbox, and context, and fetches immediately. Fold-menu choices persist across instances.
- **Conversation switch (`session` changed)**: clears and redraws the feed, resets inbox/preview/context, and shows a toast summarizing the prior conversation's event count and last timestamp.
- **Auto-follow**: enabled by default; scrolling up pauses follow, and scrolling back to the bottom (or clicking Follow) resumes.
- **Tab visibility**: polling pauses while `document.hidden` is true and catches up immediately when the tab becomes visible again.

## Edge cases

| Case | UI behavior |
|---|---|
| Empty tree | Shows `"No instances yet."` + `"Run recruit.py <directory> to add one."`; composer info line shows `"Select an instance."` |
| `state` is `unknown` | Displayed as `unknown`, not treated as an error |
| Instance `404` (`events` / `preview` / `inbox`) | Toast with backend error, deselects current instance (no silent jump to another), refreshes tree |
| `send` fails (`400` / `404`) | Shows `"Send failed: ..."` toast and preserves composer text |
| Empty inbox | Panel shows `"Inbox is empty."`; unread strip stays hidden |
| Invalid filename / missing body | Overlay shows backend status (`invalid` / `missing`) without fabricating content |
| Unmatched `tool_result` | Renders as a standalone block instead of attaching to a neighboring tool |
| Drag-selecting conversation text | Right-hand `#seq`/time column, wake dividers, and tool headers use `user-select: none` |
| Very long events / large files | Backend truncates and flags `truncated`; full files scroll inside the overlay |
| CJK / emoji | Standard monospace CSS wrapping—no manual column-width calculations |
| In-flight switch race | Generation counter (`gen`) drops stale responses from the previous instance |
| Backend unreachable | Top connection warning banner appears; existing view remains intact and recovers automatically |

## Feature scope

**Implemented**: state indicators, inbox/token/context/quota display, text search with scope & jump highlighting, wake dividers, ID-paired tool units, category folding (**Thinking** / **Tools** / **Wake**), inbox panel with `Delete`/`Mark read`, optimistic send echo, attachment staging & viewing, pushed **Files** panel with image zoom/pan/minimap, config block switching, Markdown/raw toggle, and **Watch** / **Root** / **Jobs** controls.

**Intentionally omitted**:
- Context window percentage bars (the protocol deliberately avoids guessing window sizes);
- Purely decorative animations (e.g. blinking cursors or delivery animations);
- Interactive tool-approval prompts (no backend approval mechanism exists).

## Headless self-tests (no browser required)

`dev/observer/ui/selftest.mjs` extracts the inline `<script>` from `page.html` and runs it in a lightweight DOM stub against a live `serve.py` instance backed by temporary fake instances (paired with `searchtest.mjs`). Never run against real instances; with Node.js installed (tested on Node 24), the runner creates an isolated temporary directory, runs fake conversations, and executes both suites:

```bash
python3 dev/observer/ui/run.py
```

Both scripts print their pass/fail totals at exit. Coverage includes tree indentation, block rendering, `#seq`/time column separation, incremental `after` cursors, preview lifecycle, search scope/highlighting/jumping, conversation switches, message sending (verifying on-disk `inbox/` headers and `400` error preservation), `404` deselection, empty-tree hints, unreachable-backend banners, wake dividers, ID-based out-of-order tool pairing and unmatched results, fold-menu persistence, inbox/context/unread-strip updates, and in-flight instance-switch race cancellation.
