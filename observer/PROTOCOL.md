# Observer backend protocol (v2)

The observer backend consists of `observer/observer_data.py` (disk reads, event rendering, and user-triggered write/control operations) and `observer/observer_http.py` (HTTP routing), started via `observer/observer.py` (backend only) or `observer/ui/serve.py` (adds the default `observer/ui/page.html` front end and the optional **Jobs** executor). This document is the HTTP contract followed by the front end; update it whenever backend endpoints or fields change.

In AAIO, the observer covers the **observing and operating** responsibility: it inspects disk state (opening `local/events.db` read-only and importing read-evidence and budget helpers from `instance/runtime/` so UI status matches the runtime's rules), writes user messages and attachments into instances' `inbox/`, and runs user-triggered control scripts (`watch.py`, `registry.py`, `ops.py`, `recruit.py`). Regular turns, waking, and instance messaging do **not** require the observer; only optional background **Jobs** hosted by `serve.py` depend on `serve.py` staying up.

**v2 vs. v1**: v2 replaced v1's flat `display` string arrays with structured `blocks` (each carrying its own `folded` line), added `/inbox` and `/context`, and moved `/preview` to the same `blocks` shape.

```bash
python3 observer/observer.py [--home <global dir>] [--port <port>] [--page <front-end page>]
# or, with the built-in web UI and optional Jobs executor:
python3 observer/ui/serve.py [--home <global dir>] [--port <port>] [--page <front-end page>]
# default: http://127.0.0.1:8765/   (bound to localhost only, no authentication)
# --port 0 = let the OS pick an ephemeral port (useful for tests; the URL is printed on stdout)
```

Once `init.py` has installed entries into `--bin`, you can run `observer.py` or `serve.py` directly.

## General conventions

| Convention | Notes |
|---|---|
| Binding | `127.0.0.1` only (local tool: no authentication, no CORS) |
| Encoding | UTF-8 JSON (`Content-Type: application/json; charset=utf-8`), except raw file/attachment downloads and raw attachment uploads |
| Caching | JSON responses carry `Cache-Control: no-store`; immutable pushed files and attachments use long-term private caching |
| Time | Unix timestamps (seconds) |
| Names | Instance names in URL paths must be URL-encoded (they may contain non-ASCII characters); the backend decodes them |
| Name source | Instance names follow the **registry tree** (`name` in `/api/tree`), not directory names |
| Disk & process boundaries | Reads `local/events.db` read-only; writes user messages/attachments and inbox actions into `inbox/`; keeps its own drafts, pushed files, and attention flags under `<global dir>`; runs `watch.py`, `registry.py`, `ops.py`, and `recruit.py` only on explicit user actions. **Regular turns never depend on the observer**, and instances run identically with the observer stopped |
| Errors | Always `{"ok": false, "error": "<one sentence>"}`: `404` unknown instance or file, `400` invalid parameters/body, `500` unexpected backend error |

## Blocks: how events render

Every event renders into an array of blocks (`blocks: [{...}, ...]`). Common block fields:

| Field | Notes |
|---|---|
| `kind` | `head`, `thinking`, `text`, `tool_use`, `tool_result`, `file`, `error`, or `note` |
| `text` | Expanded form (capped at 20,000 chars; sets `truncated: true` if cut) |
| `folded` | Folded one-line summary computed by the backend |
| `fold` | Default folded state (`thinking`, `tool_use`, and `tool_result` fold by default; `text` and `file` fold only beyond 8 lines) |
| `chars` / `lines` | Size of the block's full text before truncation |

Standard formatting by `kind`:

| `kind` | Folded | Expanded |
|---|---|---|
| `head` | Same as expanded | `[6] 14:05:07 model` (for `user_message`: `... wake  <wake text>`) |
| `thinking` | `[thought · 12 lines]` | `(thinking · config1) full text...` |
| `text` | `[text · 30 lines]` | Full text |
| `tool_use` | `[bash] move inbox to read` | `→ bash  move inbox to read` + arguments (without `description`) on the next line |
| `tool_result` | `[result · 12 lines]` / `[result · 12 lines · error]` | `[7] 14:05:08 result ✓ full text...` |
| `file` | `[file 0001.md · 3 lines]` | `── 0001.md (from You · budget 6) ──` + body |
| `error` / `note` | Not folded (same as expanded) | `[8] 14:05:09 error  transient: ...` |

Content-specific fields: `thinking` carries `provider` / `model`; `tool_use` carries `name` / `call_id` / `description`; `tool_result` carries `tool_use_id` / `is_error` / `exit` / `blob`; `file` carries `name` / `source` (`draft`, `inbox`, `read`, `missing`, `invalid`) / `from` / `budget` (and `attachments` when present).

**Tool pairing uses IDs**: a `tool_result`'s `tool_use_id` matches its `tool_use`'s `call_id`. Front ends must pair by ID—never by order of appearance—so concurrent or out-of-order tool results never mispair. An unmatched `tool_result` renders on its own instead of being forced into a neighboring tool block.

**Folding and truncation affect display only**: nothing sent to a model passes through the observer.

## 1. `GET /api/tree`

Returns the full instance tree with a one-line state summary per instance, plus top-level **Jobs** and **Files** summaries. **Returned order is display order** (parent first, children immediately after).

```jsonc
{
  "home": "/home/u/.aaio-home",
  "jobs": {"available": true, "running": false},
  "files": {"count": 1, "latest": "20261012-013000-1a2b3c4d"},
  "instances": [
    {
      "name": "managerA",            // registry name, used in all /api/instance/<name>/... paths
      "depth": 0,                    // nesting depth: 0 = top-level, 1 = direct child, etc.
      "has_children": true,          // owns a child registry.toml
      "path": "/abs/path/managerA/.aaio",
      "scan": true,                  // manager's own registry scan flag (null if has_children is false)
      "jobs": [                      // active background Jobs for this instance (empty if none or Jobs off)
        {"state": "running", "description": "run nightly benchmark"}
      ],
      "state": "idle",               // see state values table below
      "state_age": 7,                // seconds in this state (from since, or file mtime if absent); null if unknown
      "since": 1793700000.0,         // timestamp when this state began; null if unknown
      "last_activity": null,         // while running/interrupted: latest event, stream, subagent beat, or outbox ts; else null
      "fails": null,                 // consecutive failures while in backoff; else null
      "next_at": null,               // next retry timestamp while in backoff; else null
      "stalled": false,              // STALLED.md exists (forces state to "stalled")
      "hold": null,                  // while in hold: {"until": <ts or null>, "reason": "..."}; else null
      "inbox": 2,                    // files currently sitting in inbox/
      "attention": null,             // {"ts": <ts>, "text": "one-line note"} from ops.py attention, or null (§12)
      "session": "9f3c...",          // current conversation ID (empty string if no db yet)
      "provider": "config1",         // config block from local/config in global config.toml
      "adapter": "pi",               // adapter name from local/adapter (or null)
      "workspace": "/home/u/work",   // model working directory (deploy dir from local/workdir)
      "events": 12,                  // events in the current conversation
      "tokens": 3200,                // cumulative total_tokens in this conversation
      "updated_at": 1760000000       // timestamp of the last event, or null if none
    }
  ]
}
```

Values of `state`:

| Value | Meaning |
|---|---|
| `idle` | Nothing to do (`inbox/` has no waking messages) |
| `request` | Turn is active (calling model / adapter) |
| `tool` | Running a tool |
| `busy` | Waiting for a concurrency slot (active turns at limit); retries shortly |
| `backoff` | Waiting out retry backoff after an error, or waiting to re-wake for unarchived inbox messages |
| `stalled` | Stopped after exhausting retries or hitting a `permanent` error; recovers only on a new message |
| `stopped` | Explicitly interrupted via `ops.py stop`; recovers only on a new message |
| `hold` | Adapter recorded a wait window in `local/hold` (e.g. account usage limit); `hold` gives `until` and `reason`; resumes automatically when due |
| `interrupted` | `local/status.json` still reports a running state, but the instance holds no concurrency lock (process crashed, killed, or host rebooted) |
| `crashed` | The runtime script itself crashed (also writes `inbox/ERROR.md`) |
| `unknown` | Never run yet, or `local/status.json` is unreadable |

**`path` vs. `workspace`**: `path` is the `.aaio` instance directory recorded in the registry (`.../app/.aaio`), whereas `workspace` is the deploy directory where the model works (`.../app`, read from `local/workdir`). `workspace` is independent of any conversation and is present even for newly recruited `unknown` instances.

### Optional background Jobs (`POST /api/jobs/start` and `POST /api/jobs/stop`)

- `serve.py` attaches the optional **Jobs** executor (`jobs.available: true` in `/api/tree`); plain `observer.py` does not (`jobs.available: false`).
- **Jobs vs. regular turns**: unlike regular turns (which run inside the coding CLI and end when the turn finishes or times out), **Jobs** submitted via `./.aaio/ops.py jobs` run outside the CLI sandbox on the host, stay active when browser tabs close, and are **off by default** until explicitly enabled by the user.
- `POST /api/jobs/start` and `POST /api/jobs/stop` require `Content-Type: application/json` (blocking cross-site form requests). Turning Jobs off—or stopping `serve.py`—stops accepting new jobs and interrupts active ones.

## 2. `GET /api/instance/<name>/events?after=<seq>`

Events of an instance's **current conversation**, supporting incremental fetches via `after`.

| Parameter | Notes |
|---|---|
| `after` | Return only events with `seq > after` (optional, default `0`). Non-integer → `400` |
| Unknown `<name>` | `404` |

```jsonc
{
  "instance": "managerA",
  "session": "9f3c...",          // current conversation ID (a change signals a new conversation)
  "session_status": "active",    // active / retired; empty string without a db
  "last_seq": 12,                // seq of the last event in this conversation; 0 if empty
  "events": [
    {
      "seq": 6, "ts": 1760000005, "type": "assistant_message",
      "blocks": [
        {"kind": "head", "text": "[6] 14:05:07 model", "folded": "[6] 14:05:07 model",
         "fold": false, "chars": 18, "lines": 1},
        {"kind": "thinking", "text": "(thinking · config1) Let me see what this is about...",
         "folded": "[thought · 12 lines]", "fold": true, "chars": 1234, "lines": 12,
         "provider": "config1", "model": "deepseek-chat"},
        {"kind": "tool_use", "text": "  → bash  move inbox to read\n  {\"command\": \"mv inbox/*.md inbox/read/\", \"timeout\": 10}",
         "folded": "[bash] move inbox to read", "fold": true, "chars": 78, "lines": 2,
         "name": "bash", "call_id": "call_1", "description": "move inbox to read"}
      ]
    },
    {
      "seq": 7, "ts": 1760000008, "type": "tool_result",
      "blocks": [
        {"kind": "tool_result", "text": "[7] 14:05:08 result ✓ (no output)",
         "folded": "[result · 1 line]", "fold": true, "chars": 26, "lines": 1,
         "tool_use_id": "call_1", "is_error": false, "exit": 0}
      ]
    }
  ]
}
```

When `session` changes (idle TTL elapsed or `ops.py fresh`), the front end should clear and redraw with the new `after` cursor. Because this endpoint serves only the current conversation (the retirement note lives in the old one), the front end saves the previous `last_seq` and timestamp before clearing if it wants to summarize the prior conversation.

Legacy `auto_read` `user_note` events are filtered out of `events` (the database is untouched and `last_seq` still reflects the actual highest `seq`).

### `file` blocks inside `user_message`

Each filename in a `user_message`'s `files` array produces a `file` block. The body is resolved from the observer's delivery draft first (§6), then `inbox/<name>`, then `inbox/read/<name>`.

```jsonc
{
  "kind": "file", "folded": "[file 20261010-101112-user.md · 1 line]",
  "text": "  ── 20261010-101112-user.md (from You · budget 6) ──\n    please have a look at X",
  "fold": false, "chars": 62, "lines": 2, "name": "20261010-101112-user.md",
  "source": "draft", "from": "You", "budget": 6
}
```

- `source`: `draft` (observer sent log), `inbox` (still in `inbox/`), `read` (archived in `inbox/read/`), `missing` (unavailable), or `invalid` (unsafe filename).
- Leading `to:`, `from:`, and `budget:` routing headers are stripped from `text` and exposed in `from` / `budget`.
- One wake expands at most 10 files (`MESSAGE_FILES_MAX`; extra files collapse into `... N more files not shown`), and each rendered file block is capped at 4,000 characters including its header and indentation (`FILE_SHORT * 2`, setting `truncated: true`).

### Full original message: `GET /api/instance/<name>/file?name=<file name>`

Returns the **unstripped original** message (with `to:` / `from:` / `budget:` / `attach:` headers intact), capped at 512 KB (`FILE_FULL_MAX`):

```jsonc
{
  "ok": true, "instance": "managerA", "name": "20261010-101112-user.md",
  "source": "draft",       // draft / inbox / read / missing / invalid
  "from": "You", "budget": 6, "size": 58, "truncated": false,
  "text": "to: managerA\nfrom: @user\nbudget: 6\n\nplease have a look at X\n"
}
```

Resolution order matches `file` blocks: observer delivery draft (`draft`, rebuilt from stored fields with headers) → `inbox/<name>` (`inbox`) → `inbox/read/<name>` (`read`) → `missing` (empty `text`). Unsafe filenames return `source: "invalid"`.

## 3. `GET /api/instance/<name>/preview`

Returns in-flight output **not yet stored in `local/events.db`**, using the same `blocks` shape:

```jsonc
{
  "instance": "managerA", "kind": "stream",
  "blocks": [
    {"kind": "thinking", "text": "(thinking) let me think", "folded": "[thought · 1 line]",
     "fold": true, "chars": 15, "lines": 1, "streaming": true}
  ]
}
```

| `kind` | Meaning |
|---|---|
| `"stream"` | The model is generating (assembled from the deltas in `response.part`) |
| `"tool"` | A running tool preview (tail of `running/<id>.out`; blocks carry `running: true`) |
| `null` | Nothing unstored to preview (`blocks` is empty) |

Render preview blocks below the event stream styled distinctly as unsaved live output, and remove them once `kind` becomes `null`.

## 4. `GET /api/instance/<name>/inbox`

Lists messages currently remaining in `inbox/`, with bodies, senders, read evidence, and wake-log flags. Read evidence uses the exact same `instance/runtime/inbox_read_evidence.py` logic as automatic archiving; merely appearing in a wake event does **not** count as read. `read_count` counts archived files in `inbox/read/` (and legacy `inbox/done/`), which are not listed.

```jsonc
{
  "instance": "managerA", "session": "9f3c...", "count": 2, "read_count": 1,
  "files": [
    {
      "name": "20261010-101112-user.md",
      "kind": "user",          // user (sent via observer) / peer / backlog / error / unknown
      "state": "unread",       // unread = no read evidence; read_pending = read evidence exists, file still in inbox/
      "in_log": true,          // filename appeared in a wake event in the current conversation
      "from": "You",           // @user -> "You", @system -> "System", absent -> null
      "budget": 6,             // budget: header (absent -> null, treated as 1)
      "wakes": true,           // budget != 0 (budget: 0 delivers without waking)
      "size": 39, "mtime": 1760000000,
      "chars": 3, "text": "aaa",   // header-stripped body (up to 2,000 chars)
      "truncated": false
    },
    {
      "name": "ERROR.md", "kind": "error", "state": "read_pending", "in_log": false,
      "from": null, "budget": null, "wakes": true, "size": 812, "mtime": 1760000100,
      "chars": 800, "text": "# The last tick failed..."
    }
  ]
}
```

## 5. `GET /api/instance/<name>/context`

Reports approximate context size for the next request—raw counts and estimates only (**no guessed context window or percentage**).

```jsonc
{
  "instance": "managerA", "session": "9f3c...", "session_status": "active",
  "parts": {
    "system": {"chars": 395},   // IDENTITY.md
    "tools":  {"chars": 354},   // adapter/tools/*.json declarations (0 for black-box adapters)
    "events": {"chars": 346},   // events in current conversation sent to the model
    "total":  {"chars": 1095}
  },
  "pinned": null,               // latest assistant_message with usage, or null
  "added_chars": 0,             // model-visible chars added since pinned
  "estimate_tokens": 365,       // with prompt_tokens anchor: prompt_tokens + added_chars/3; else total/3
  "chars_per_token": 3,
  "events": 8,
  "last_event_ts": 1760000099,
  "ttl_minutes": 50,            // SESSION_TTL_MINUTES from the instance's instance/runtime/run.py
  "expired": false              // true when past TTL, retired, or marked fresh (next wake starts a new conversation)
}
```

When `pinned` is present:

```jsonc
"pinned": {
  "seq": 6, "ts": 1760000005,
  "prompt_tokens": 1000, "completion_tokens": 10, "total_tokens": 1010
}
```

- `pinned.prompt_tokens` is the exact input token count of that single request (including cache read/creation tokens where reported by the adapter).
- When `expired` is `true` and the instance is not actively running, the front end displays context as `0` (matching `roster.py`), because the next wake will start a fresh conversation. Running turns are never cut off by TTL.
- `error` and `user_note` events are excluded from `events.chars`.

## 6. `POST /api/instance/<name>/send`

Writes a message into `<instance>/inbox/` and optionally nudges `watch.py` (`SIGUSR1`) so the user does not wait for the next poll cycle (up to 60 seconds).

```http
POST /api/instance/managerA/send
Content-Type: application/json

{"text": "please have a look at X", "budget": 6, "wake": true}
```

| Field | Required | Notes |
|---|---|---|
| `text` | yes (unless `attachments` is non-empty) | Message body (empty/whitespace without attachments → `400`) |
| `budget` | no | Non-negative integer (no upper cap; default `6`). Only raises the instance's balance, never lowers it |
| `wake` | no | Boolean, default `true`; signals `watch.py` to scan immediately |
| `attachments` | no | Array of staged upload IDs (§14) |

Response (includes `message` for immediate optimistic display):

```jsonc
{
  "ok": true, "instance": "managerA",
  "path": "/abs/path/managerA/.aaio/inbox/20261010-101112-user.md",
  "budget": 6, "woke": true,
  "message": {
    "ts": 1760000000, "instance": "managerA",
    "name": "20261010-101112-user.md", "from": "You",
    "budget": 6, "text": "please have a look at X", "state": "unread"
  }
}
```

Written inbox file format (`@` prefix denotes non-instance senders such as `@user` and `@system`):

```text
to: managerA
from: @user
budget: 6

please have a look at X
```

- **Drafts**: the observer also appends a record to `<global dir>/observer/sent.jsonl` so message text remains viewable in the UI even after the instance moves or deletes the inbox file. Same-second sends get `-2`, `-3`, … suffixes instead of overwriting.
- **Wake nudge**: sending `SIGUSR1` to `watch.py` is best-effort and never fails the HTTP response. `budget: 0` does not nudge; if `watch.py` is stopped or the instance's registry has `scan = false`, `woke` reflects only whether the signal was sent.

## 7. `GET /`

Serves the front-end HTML page configured via `--page <file>` (`observer/ui/serve.py` defaults to `observer/ui/page.html`). The backend reads the file fresh on every request so front-end edits take effect on browser reload without restarting the server. Without `--page` (or if missing), `/` returns a minimal placeholder listing API routes.

## 8. `GET /api/registries`

Returns all registries in the tree along with their `scan` switches and whether `watch.py` is running:

```jsonc
{
  "home": "/.../.aaio-home",
  "watch": {"running": true, "pid": 1234},
  "registries": [
    {
      "path": "/.../.aaio-home/registry.toml", "owner": "", "owner_path": "/.../.aaio-home",
      "scan": true, "error": null,
      "instances": [{"name": "managerA", "path": "/.../managerA/.aaio", "role": "manager",
                     "exists": true, "has_table": true}],
      "problems": []
    },
    {
      "path": "/.../managerA/.aaio/registry.toml", "owner": "managerA",
      "owner_path": "/.../managerA/.aaio", "scan": false, "error": null,
      "instances": [{"name": "workerA1", "path": "/.../workerA1/.aaio", "role": "worker",
                     "exists": true, "has_table": false}],
      "problems": []
    }
  ]
}
```

- The root registry comes first (`owner: ""`), followed by subordinate tables (including tables with `scan: false`).
- `scan` defaults to `false` for manager groups (`init.py` creates the root registry with `scan = true`).
- `problems` flags mismatches such as missing instance directories or a `manager` missing its child registry; `error` is non-null if a table cannot be read or parsed.

## 9. `POST /api/registry/scan`

Toggles `scan` on one registry by invoking the repository's `instance/registry.py <table> scan on|off`.

```json
{"path": "/.../managerA/.aaio/registry.toml", "scan": true}
```

| Field | Required | Notes |
|---|---|---|
| `path` | yes | Full path to a registry belonging to this tree |
| `scan` | yes | Boolean (`true` = `on`, `false` = `off`; non-boolean → `400`) |

Returns `{"ok": true, "scan": true, "error": null, "output": "..."}` (or `ok: false` with `error`). Only the `scan` setting changes; instance entries are untouched.

## 10. `POST /api/watch/start` and `POST /api/watch/stop`

Starts or stops the resident watcher (`watch.py <root registry> --daemon` / `--stop`). Both take an empty JSON object `{}`.

- `POST /api/watch/start`: returns `{"ok": true, "running": true, "pid": 1234, "error": null, "output": "..."}`. Waits up to 2 seconds for the daemonized `watch.py` to write `watch.pid`. Only one watcher may run per root registry (`watch.lock` rejects duplicates with `ok: false`).
- `POST /api/watch/stop`: stops `watch.py` (global pause—no new wakes fire; active turns finish normally).

## 11. `POST /api/instance/<name>/stop` and `.../fresh`

User-triggered actions that invoke the instance's `ops.py` (neither modifies `local/events.db`):

- **`POST /api/instance/<name>/stop`**: interrupts the running turn via `ops.py stop` (kills the turn's process group/namespace, clears `local/inflight`, sets `budget: 0` on current inbox messages so the next tick stays `idle`/`stopped`). Accepts optional `{"jobs": true}` to first run `ops.py jobs stop --all` (cancelling the instance's active Jobs with `budget: 0` receipts) before interrupting the turn.
- **`POST /api/instance/<name>/fresh`**: runs `ops.py fresh` so the **next wake** starts a new conversation (and new CLI session) without disturbing any currently running turn.

Both return `{"ok": true, "output": "..."}` or `{"ok": false, "error": "..."}`.

## 12. Attention flags: `attention` and `POST /api/instance/<name>/seen`

An instance can run `./.aaio/ops.py attention [one-line note]`, writing a small JSON file in `<global dir>/attention/` (`{"instance", "name", "ts", "text"}`) without touching instance files or waking anyone.

- **Read**: `/api/tree` includes `"attention": {"ts": ..., "text": "..."}` (or `null`) on each matching instance row.
- **Clear**: when the user explicitly clicks an instance in **Instances** or **Recent**, the front end calls `POST /api/instance/<name>/seen` (body `{}`). The backend deletes the flag file in `<global dir>/attention/` and returns `{"ok": true, "instance": "...", "cleared": true|false}`. Automatic default selection and search jumps do not clear attention.

## 13. Pushed files (`/api/files`)

Instances share files with the user via `./.aaio/ops.py push <file> [one-line note]` (copied to `<global dir>/files/<id>/data` alongside `meta.json`, max 20 MB per file; IDs look like `20261012-013000-1a2b3c4d`).

| Endpoint | Returns |
|---|---|
| `GET /api/tree` | Top-level `"files": {"count": n, "latest": "<newest id>" \| null}` (avoids polling `/api/files`) |
| `GET /api/files` | `{"files": [{id, name, from, ts, size, kind, note}, ...], "count", "total_bytes"}`, newest first |
| `GET /api/files/<id>` | Metadata + `text` (only for `kind: "text"`, up to 200 KB) + `truncated` |
| `GET /api/files/<id>/raw[?download=1]` | Raw file content (non-JSON) |
| `POST /api/files/<id>/delete` | `{"ok": true, "id": "..."}` |
| `POST /api/files/delete-all` | `{"ok": true, "removed": n}` |

`kind` is `image` (`png`, `jpg`, `jpeg`, `gif`, `webp`, `svg`), `pdf`, `text` (UTF-8 prefix without NUL), or `other`.

**Security headers**: because pushed files come from model output and the local server has no auth, `/raw` serves only images with `image/*` content types and forces everything else (and `?download=1`) to `application/octet-stream` with `Content-Disposition: attachment`, always setting `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox; default-src 'none'; style-src 'unsafe-inline'`. The front end displays images only via `<img>` and text via `textContent` (never injecting untrusted HTML).

## 14. Attachments (`upload` → `send` → `attachment`)

Attachments use `attach: <absolute path>` headers pointing under `<instance>/inbox/files/<message name without .md>/`. Between instances, `deliver.py` copies attachments automatically; from the observer UI, uploads go through staging first:

- `POST /api/instance/<name>/upload?name=<file name>`: raw file bytes in request body (not JSON, ≤ 20 MB). Saved to `inbox/files/.staging/<upload id>/<basename>`; returns `{"ok": true, "id": "...", "name": "...", "size": n, "image": bool, "path": "<abs path>"}`.
- `GET /api/instance/<name>/uploads`: lists staged uploads `{"count": n, "uploads": [{id, name, size, mtime, image, path}]}`. Unsent uploads older than 24 hours (or incomplete uploads older than 10 minutes) are pruned automatically.
- `POST /api/instance/<name>/uploads/<upload id>/delete`: removes a staged upload.
- `POST /api/instance/<name>/send` with `"attachments": [upload ids...]`: moves staged files into `inbox/files/<message name>/` (deduplicating with `-2`, …), writes `attach:` headers, and defaults empty `text` to `"(see attachments)"`. Unknown upload IDs return `400` without writing anything.
- `file` blocks and `/inbox` entries include `attachments: [{path, name, size, image, exists}]`.
- `GET /api/instance/<name>/attachment?path=<absolute path>[&download=1]`: streams attachment bytes only when `path` resolves inside that instance's `inbox/files/` (otherwise `404`), using the same security headers as `/api/files/<id>/raw`.

## 15. Inbox actions and config switching

- `POST /api/instance/<name>/inbox/action`: `{"name": "<file name>", "action": "delete" | "read"}`. Rejects path separators, dotfiles, symlinks, and missing files (`400`/`404`).
  - `delete`: deletes `inbox/<name>` → `{"ok": true, "instance", "name", "action": "delete"}`.
  - `read`: moves `inbox/<name>` into `inbox/read/` (adding `-2`, … if a different file already has that name) → `{"ok": true, "instance", "name", "action": "read", "archived_as": "<name>"}`.
- `POST /api/instance/<name>/switch`: `{"config": "<block name>"}`. Reads the chosen `[config*]` block (and its `adapter` tag, if any) from `<global dir>/config.toml` and invokes `<global dir>/recruit.py --switch`. Refuses with `ok: false` if the instance is running or validation fails; on success returns `{"ok": true, "error": null, "output": "...", "config": "<new block>", "adapter": "<new adapter>"}`.

## 16. Quota snapshots and instance management

- `GET /api/instance/<name>/quota`: returns the account quota snapshot from `local/quota.json` (borrowing the newest snapshot from another instance sharing the same `adapter` + `config` block when absent or older):
  `{"instance", "adapter", "config", "available", "from_instance", "source", "ts", "age", "status", "resets_at", "windows", "note"}`. Never errors when an adapter does not report quota (`available: false`).
- `GET /api/recruit/options`: returns available adapters, global config block names (and their `adapter` tags, never block contents), and existing managers: `{"home", "adapters", "configs", "managers", "error"}`.
- `POST /api/instances`: recruits an instance via `<global dir>/recruit.py` from `{"path", "role", "manager"?, "name"?, "description"?, "adapter"?, "config"?}` (`path` must be an absolute workspace path; `role` is `manager`, `worker`, or `chatbot`; `manager` is required for `worker`).
- `POST /api/instance/<name>/remove`: deregisters an instance via `recruit.py --remove` (optional `{"force": true}`); removes only the registry entry and never deletes files on disk.

## Backend responsibilities and deliberate omissions

**Computed by the backend** (front ends do not recompute these): block foldability and folded summaries; inbox `unread` vs. `read_pending`, `in_log`, and message `kind`; draft vs. disk body resolution; context character counts and `estimate_tokens`; timestamp prefixes and truncation markers.

**Deliberately not provided**:
- A directory listing of `inbox/read/` (the inbox returns `read_count`; individual messages can still be retrieved by name);
- Interactive tool approval / authorization prompts;
- HTML or Markdown rendering (raw text + block structure is returned; rendering belongs to the front end);
- Guessed context window sizes or utilization percentages;
- Anything that mutates model inputs (display folding, truncation, and drafts affect the UI only).
