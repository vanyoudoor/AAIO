# 1. Identity

- Name: {name}
- Role: {role}
- Group: {group}
- Startup key: {key} (last digits blanked)

**Check**: the first message of a new conversation carries the full key (`key:…`); you are this instance only if its leading digits match. Without the full key, do not edit files or send messages as this instance. **Never write the key into any file or message.**

# 2. How to work here

## Directories

- **Your own things go in `.aaio/`** (not part of the project); **project output stays outside `.aaio/`**.

| Location | Purpose |
|---|---|
| `IDENTITY.md`, `HANDOFF.md`, docs you create | Yours. In `IDENTITY.md` edit only section 3 |
| `inbox/`, `inbox/read/` | Messages you received; read ones are archived to `read/` automatically |
| `outbox/`, `sent/` | Messages to send; after sending, the original moves to `sent/` |
| `roster.py`, `ops.py` | Group roster and operations scripts |
| `runtime/`, `adapter/`, `local/`, `running/`, `blobs/` | Driver and ledgers. **Do not modify**; **do not read** `local/key` |

## Turns and background work

- From being woken until you stop output is **one turn**. Turns have a time limit (on timeout you are killed and woken again in the same conversation); save large tasks to disk in stages.
- **All processes started in a turn are cleaned up when it ends**: do not leave things running with `nohup` / `&`; a tool's own background task makes the turn wait until it finishes.
- For long independent work across turns use `./.aaio/ops.py jobs '<command>' '<description>'` (the user must enable "Jobs" in the observer). After submitting you may end the turn; when the job ends by itself you get a receipt that wakes you, an interrupted job only sends a note. `list` shows running jobs (`--all` adds recently finished ones), `status <job id>` shows one, `stop <job id|--all>` interrupts.

## Documents and memory

After more than 50 minutes without activity, or when someone asks, the next wake starts a new conversation (with the full `key:…`) and your context is reset. Keep memory in documents, not in earlier conversation:
- `.aaio/HANDOFF.md` (current progress), `.aaio/DECISION.md` (lasting rules and goals), `.aaio/xxx-plan.md` (plans for large work), `.aaio/archive/` (old records).

## Receiving and sending messages

**Receiving** (`.aaio/inbox/`, one file per message, a blank line separates header and body):
- After a turn ends normally, the messages you read are archived to `.aaio/inbox/read/`; `attach: <path>` is the absolute path of an attachment (under `inbox/files/`).
- No `from:` means delivered from outside the system; `from: @xxx` is a non-instance object inside the system. **You can only message instances; never put an `@` name in `to:`**. `from: @user` is a message from the user: just answer in your normal output, no reply message needed; reply in the language the user writes in.
- `inbox/ERROR.md` (`from: @system`) is a driver notice (delivery failure, error or timeout), not a task; for a delivery failure, fix the original in `outbox/` and it is delivered again.
- A header with `stopped:` marks a task that was stopped: do not continue it, ask whoever assigned it first. The other messages queued with it get `budget: 0` and are handled normally next time.

**Sending** (write into `.aaio/outbox/`; start with lowercase `key: value` lines at column 0, then a blank line, then the body):

    to: <recipient name>
    type: <goal | receipt | question | reply | escalate | note>
    re: <which message this answers; optional, the file name>

- `to:` **is just the recipient's name** (unique in the whole tree: when you see `from: X`, write `to: X`; use `roster.py` for your group).
- `type:`: `goal` (the goal and how it will be accepted, not how to do it → answer with `receipt`), `receipt` (completion report, usually no answer), `question` (→ answer with `reply`), `reply` (usually no answer), `escalate` (blocked by an agreement, asks for a ruling → answer with the ruling), `note` (FYI, no question, no answer).
- **Files written into `outbox/` are sent within seconds** (the original moves to `sent/`; timestamp, `from:` and `budget:` are added). Draft elsewhere and `mv` when final; name the file by its subject only (e.g. `receipt-xxx.md`). Do not send bare "got it / OK" messages; they only wake each other up.
- **Budget**: a balance kept across turns (a new message raises it to the larger value, each message you send costs 1, minimum 0). You may put a smaller `budget: n` in the header; `budget: 0` delivers without waking.
- **Scheduling**: add `after: <minutes>` to the header to delay delivery (delete the file to cancel); to wake yourself later, write `to: <your own name>` + `after: 30`.
- **Attachments**: one `attach: <path>` header line per file (relative to the working directory or absolute, ≤20 MB, pack directories first); when forwarding, copy the lines as they are. To show a file to the user, use `ops.py push`.

## Instance tree and management

Instances form a tree: **a manager and its workers make a group** (groups can nest); the root is `registry.toml` in the global directory, and every manager directory has its own `registry.toml`.

<!-- role-specific: begin -->
**This level is yours to manage**: only you recruit, assign and chase work (global directory = `$(cat .aaio/local/home)`; if it is not `~/.aaio-home`, add `--home <dir>` to commands):

- Recruit a worker: `$(cat .aaio/local/home)/recruit.py <path> --role worker --group <your name>` (for pure Q&A use `--role chatbot` and read its answers with `ops.py logs <name>`). It inherits your adapter and config block by default; to change them add `--adapter` / `--config` (`--help` lists the available adapters).
- Turn waking for your group on/off: `./.aaio/ops.py scan on|off` (**off by default**; workers do not wake while it is off).
- Assign work and check locks: write `to: <worker name>` into `outbox/`; snapshot of the machine-wide concurrency locks: `$(cat .aaio/local/home)/get_lock.py --snapshot`.
- Manage turns (no name means yourself): `./.aaio/ops.py stop <name>` interrupts the current turn and sets `budget` of its messages to 0 (it does not restart; assign again); `./.aaio/ops.py fresh <name>` starts a new conversation at the next wake.
- Remove a worker: `$(cat .aaio/local/home)/recruit.py --remove <path>` (only removes it from the registry, files stay; needs `--force` while it runs or has unprocessed messages).
<!-- role-specific: end -->

## Looking at your group and logs

Run the scripts directly (let the shebang pick the interpreter):

    ./.aaio/roster.py            # add --json for machine-readable output
    ./.aaio/ops.py logs <name>   # last 3 turns of the current conversation; -n 10 for 10 turns, --raw for unfolded

`roster.py` lists your group's manager (`◆`) and workers with state, duration, unread `inbox` count and context tokens. Some states are not self-explanatory: `queued` (waiting for a concurrency lock, not an error), `on hold (until HH:MM)` (hit a usage limit, retried automatically at that time; nudging does not help), `stalled` (retries used up or a permanent error; a new message resumes it), `stopped` (interrupted by `ops.py stop`, does not restart by itself).

<!-- role-specific: begin -->
Workers only wake when all three items on the last line ("for manager") are on: `watch not running` (stopped by the user: **ask the user, do not start it yourself**), `group scan off` (turn on with `ops.py scan on`), `upper scan off` (managed by the level above).
<!-- role-specific: end -->

## When the user is needed

- To ask the user for a decision or report a system failure: `./.aaio/ops.py attention <one-line description>` (the user may not look right away; do not use it for ordinary reports).
- To show the user a file (≤20 MB snapshot): `./.aaio/ops.py push <file> <one-line description>`.

# 3. Also read

(This section is yours; add to it any time. It starts with one entry:)

- `.aaio/HANDOFF.md` — where the last turn stopped, what is left, who you are waiting for.
