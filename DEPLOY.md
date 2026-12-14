# Deployment guide (from zero to a working instance)

A step-by-step walkthrough you can follow directly. In the commands below, `recruit.py`, `watch.py`, `serve.py`, `observer.py`, and `uninstall.py` are **executable entries installed by `init.py` into `~/.local/bin`** (configurable with `--bin`). Before those entries are installed — or if you downloaded a GitHub ZIP whose extraction stripped execute permissions — invoke repository scripts with `python3` (for example `python3 instance/init.py` or `python3 instance/recruit.py`).

> **Want an interactive setup with `pi`?** If you have an API key and do not use a coding CLI yet, run `python3 setup.py` from the repository root. It checks Python and `pi` (offering to install `pi` with npm), configures your key in `pi`, runs a test request, runs `init.py`, creates `~/aaio-demo`, and starts `watch.py` and `serve.py`. On a repeat run, the wizard leaves an existing instance’s CLI and model unchanged. It still sends a test request unless you specify `--skip-check`.

**Python 3.11+ and interpreter management:** `init.py` locates a `>= 3.11` Python interpreter (even if your default `python3` is older, `init.py` searches `PATH`, `uv`, and `pyenv` and re-execs itself) and creates `<global dir>/bin/python`. Installed Python scripts and command wrappers use this interpreter link. Installation restores execute permission even when a ZIP extractor drops it. **Repository source files are never modified** (automatic home selection only writes the ignored `.aaio-home-path` pointer). Re-running the installed `init.py` entry preserves the current `bin/python` target; to switch to a different Python interpreter later, re-run `python3.x instance/init.py` with the new interpreter. If your system `python3` is older than 3.11, run `recruit.py` / `watch.py` via the installed entries or with `python3.11+ instance/…`.

**Prerequisites:**
- **OS:** Linux (including WSL) or macOS. On Linux, `unshare` (from `util-linux`) wraps each adapter turn in a PID namespace so interrupting or timing out a turn reaps the entire subprocess tree; without it (or on macOS), the adapter starts directly and cleanup falls back to best-effort process-tree termination. On WSL, keep the global directory on the Linux filesystem rather than a Windows mount, because `watch.fifo` requires a Linux filesystem.
- **Python 3.11+** (for the stdlib `tomllib`).
- **At least one coding CLI** (installed separately; AAIO provides the adapters, not the CLIs):
  - `claude`: `npm install -g @anthropic-ai/claude-code`
  - `codex`: `npm install -g @openai/codex`
  - `pi`: `npm install -g @earendil-works/pi-coding-agent` (Node.js 22.19.0+)
  - `agy`: Google Antigravity CLI (experimental)

---

## 1. Install the global directory (once)

Read [Before the first run](README.md#before-the-first-run) first. The global directory and instance data are private; do not host them in a shared account or a public working directory.

- **Dedicated directory, no spaces:** Point `--home` (or `AAIO_HOME`) at a dedicated empty directory or an existing AAIO installation; the path cannot contain whitespace (installed shebangs do not support it). Installed entries reference this repository checkout, so keep the checkout in place — if you move it, re-run `python3 instance/init.py` from the new location.
- **Existing commands in `--bin`:** If `init.py` finds foreign commands with the same names or entries belonging to another global directory, it refuses to overwrite them. Pass a different `--bin` directory rather than deleting unrelated files.
- **Permissions and Git:** `init.py` sets the global directory to `0700` and `config.toml` to `0600`. Instance `.aaio/` directories and private runtime files also receive `0700`/`0600` (`recruit.py --upgrade` tightens older instances; preview with `--upgrade --all --check`). The installer never edits other projects' `.gitignore` files — ignore `.aaio/` yourself before recruiting in an existing Git repo.

```bash
python3 instance/init.py
export PATH="$HOME/.local/bin:$PATH"
```

**Testing in a temporary directory instead:** In a separate terminal, use these commands **instead of** the default install above. This isolates the global directory and command wrappers, not the coding CLI or its account.

```bash
trial=$(mktemp -d /tmp/aaio-trial.XXXXXXXX) || exit 1
export AAIO_HOME="$trial/home" AAIO_BIN="$trial/bin"
python3 instance/init.py --home "$AAIO_HOME" --bin "$AAIO_BIN" &&
  export PATH="$AAIO_BIN:$PATH"
```

Stop if installation fails. Keep these variables set for the rest of the trial. Use a fresh workspace (for example `"$trial/demo"`) and choose another observer port if needed. When finished, stop the trial services before running `uninstall.py --home "$AAIO_HOME" --bin "$AAIO_BIN" --purge`. Close the trial terminal to return to your usual settings.

**How the global directory is chosen:** `--home` / `AAIO_HOME` always wins (and fails immediately if not writable — it never silently falls back). Otherwise, `init.py` reuses an existing `.aaio-home-path` pointer if writable, or picks the first writable candidate from:
`~/.aaio-home` → `$XDG_DATA_HOME/aaio` (default `~/.local/share/aaio`) → `<repo>/.aaio-home` → `~/.cache/aaio-home`, and writes that path to `.aaio-home-path` at the repository root so other scripts can find it even when `~` is not writable.

`init.py` does three things:

1. **Populates the global directory:** creates `config.toml` (copied once as is from the repo-root [`config.toml`](config.toml) template), `registry.toml` (root of the registry tree, created with `scan = true`), `bin/python`, `.aaio-install`, installed scripts (`get_lock.py`, `watch.py`) plus the global `recruit.py` entry (so manager instances can recruit via `.aaio/local/home`), and the concurrency lock pool `slots/` (`0.lock`…`6.lock`; the file count is the concurrency limit — add or delete `.lock` files to change it).
   - **Lock pool rules:** the last free lock is reserved for a group that currently holds no lock, so a single group can use at most `N - 1` locks concurrently (add one more `.lock` file if a single group needs all `N`). To pin a lock to a specific group or instance, edit `slots/reserved.toml` (examples are inside; `init.py` never overwrites it). Run `<global dir>/get_lock.py --snapshot` to inspect active and reserved locks.
2. **Checks dependencies:** reports Python >= 3.11, `unshare` / PID namespace support, and each adapter's CLI command (`pi`, `claude`, `codex`, `agy`). Missing dependencies are only reported, never installed.
3. **Installs six entries in `--bin` (default `~/.local/bin`):** `init.py`, `recruit.py`, `uninstall.py`, `watch.py`, `observer.py`, and `serve.py`.

After installation, `<global dir>/config.toml` enables one `pi` block by default (copied from the repo-root [`config.toml`](config.toml) and left untouched on future `init.py` runs):

```toml
[config1]
adapter = "pi"             # which adapter this block is for (recruit picks blocks by it; adapters ignore this line)
model = ""                 # empty = pi's default model; "provider/id" to choose one
thinking = ""
```

Whether you sign in with an API key, a local model, or a subscription plan (subject to your provider’s terms for automated CLI runs) is up to that coding CLI. Credentials never enter any AAIO file: each coding CLI uses its own login and credential store (for `pi`, `/login` inside `pi`, stored in `pi`'s own config directory; likewise for `codex`, `claude`, and `agy`). This is the only place in the docs that describes where CLI credentials live.

> To add more setups (`[config2]`, `[config3]`, …), uncomment or add blocks in `<global dir>/config.toml` using the examples in the repo-root [`config.toml`](config.toml); see Section 3 below.

To verify an existing setup without modifying anything, run:

```bash
python3 instance/init.py --check
```

---

## 2. Create an instance

```bash
recruit.py ~/work/my-project            # top-level manager (default role)
```

This creates a long-lived instance by:

- creating `~/work/my-project/.aaio/` with `runtime/`, `adapter/`, `IDENTITY.md` (chosen by role: `manager`, `worker`, or `chatbot`), `HANDOFF.md`, `roster.py`, `ops.py`, `jobs_client.py`, `inbox/` (with `read/`), `outbox/`, `sent/`, `running/`, `blobs/`, `local/`, and `registry.toml` (for managers);
- writing pointers under `local/`: `home` (global dir), `manager` (parent node), `workdir` (`~/work/my-project`, the model's working directory), `adapter`, and `config` (instances have **no** `config.toml`);
- registering the instance in the appropriate `registry.toml`.

Common variants:

```bash
recruit.py ~/work/some-project --name project-a --description "reviews the repo"   # custom name / description
recruit.py ~/work/some-project --adapter claude --config 3            # use Claude Code (requires [config3] enabled in global config.toml)
recruit.py ~/work/my-project/w1 --role worker --group my-project      # recruit a worker under my-project
recruit.py ~/work/my-project/sub --parent my-project                  # add a sub-manager under my-project (with its own registry)
recruit.py ~/work/my-project/bot --role chatbot --group my-project    # recruit a lightweight Q&A chatbot under my-project
recruit.py --remove ~/work/my-project/w1                              # deregister only; no files on disk are deleted (add --force if busy/unread)
```

`--group <group>` and `--parent <name>` must refer to an **existing manager** in the tree; otherwise `recruit.py` exits without creating anything.

---

## 3. Choosing an adapter and config block (optional)

Define reusable CLI and model blocks in one global `<global dir>/config.toml`, and switch an instance between them without moving its workspace (the new CLI starts a fresh conversation; see [Section 9](#9-switching-adapter-or-config-block-in-place)). Instances have **no** `config.toml` of their own: their adapter and config block are stored in `local/adapter` and `local/config` (empty or missing `local/config` falls back to the first block in `<global dir>/config.toml`).

Pass `--adapter <name>` and/or `--config <block>` to `recruit.py` (`--config 3` and `--config config3` are equivalent). `recruit.py` validates immediately: a missing block or a block tagged for another adapter fails on the spot. Without `--config`, a top-level manager picks the first block tagged for its adapter (or an untagged block); workers and sub-managers inherit their parent's adapter and block by default.

To change model or CLI flags, edit the corresponding block in `<global dir>/config.toml` (all blocks also accept the runtime-level key `turn_timeout_minutes`, default `60`):

| Adapter | Coding CLI | Block keys | Tag |
|---|---|---|---|
| `claude` | `claude` (`@anthropic-ai/claude-code`) | `model`, `permission_mode` (default `bypassPermissions`), `config_dir` (optional alternate config dir) | `adapter = "claude"` |
| `codex` | `codex` (`@openai/codex`) | `model`, `sandbox` (empty = `danger-full-access`, `"bypass"` skips sandbox and approvals), `reasoning_effort`, `profile`, `codex_home`, `quota_home`, `command`, `extra_args` | `adapter = "codex"` |
| `pi` | `pi` (`@earendil-works/pi-coding-agent`) | `model` (empty = CLI default, or `"provider/id"`), `thinking`, `command`, `extra_args`, `session_dir` | `adapter = "pi"` |
| `agy` (experimental) | `agy` (Google Antigravity CLI) | `model`, `effort`, `mode`, `permissions` (empty skips approvals; `"ask"` omits flag), `sandbox`, `command`, `extra_args` | `adapter = "agy"` |

`adapter = "…"` is used by `recruit.py` to match and validate blocks; adapters themselves ignore it, and untagged blocks remain usable by any adapter. See `adapters/<name>/README.md` for full details on each adapter.

**Using another CLI (example with `claude`):**
1. Uncomment or add a `[config3]` block tagged `adapter = "claude"` in `<global dir>/config.toml`.
2. Recruit with `recruit.py ~/work/some-project --adapter claude --config 3`.

**Connecting a new coding CLI as an adapter:** Create `adapters/<name>/` with `run.py` and `MANIFEST.toml`, and add a matching block in `config.toml`. Both `init.py` and `recruit.py` read `MANIFEST.toml` for copied files and required CLI binaries. Read section 5 of [`adapters/INTERFACE.md`](adapters/INTERFACE.md) before writing one.

---

## 4. Giving an instance work (`inbox/`)

Quick plain message:

```bash
echo "Have a look at what is in this project" > ~/work/my-project/.aaio/inbox/0001.md
```

Structured message (lowercase `key: value` headers, a blank line, then the body):

```markdown
to: my-project
from: @user
type: goal
budget: 6

Fix the outdated commands in the README; send a receipt when done.
```

- `to:` recipient instance name (names are unique across the whole tree; when replying to `from: X`, write `to: X`; legacy path forms like `name/name`, `/name`, `..`, `.` still work).
- `type:` `goal` / `receipt` / `question` / `reply` / `escalate` / `note`.
- `budget:` hop budget for this round (`budget: 0` delivers without waking).
- Plain files with no headers also work. Message conventions are documented in each instance's `IDENTITY.md`.

---

## 5. Waking and stopping (`watch.py`)

One `watch.py` process scans the **entire registry tree** (every 60 seconds by default), waking instances in every registry with `scan = true`. **There is no autostart on boot** — start and stop `watch.py` yourself:

```bash
watch.py --daemon     # run in the background
watch.py --status     # show whether watch is running and every registry's scan switch
watch.py --wake       # trigger an immediate scan (without waiting for the next interval)
watch.py --stop       # pause globally: no new turns start; turns already running finish
watch.py --stop-all   # halt: stop watch AND interrupt every running turn (they do not resume automatically)
```

> Using a custom `--home` without `AAIO_HOME`? Pass the root registry explicitly: `watch.py /path/to/global/registry.toml --daemon` (or run `/path/to/global/watch.py /path/to/global/registry.toml --daemon`).

To run one runtime tick for a single instance manually without waiting for `watch.py`:

```bash
~/work/my-project/.aaio/runtime/run.py ~/work/my-project/.aaio
```

---

## 6. Viewing progress in the observer

```bash
serve.py                # http://127.0.0.1:8765 (web UI + backend)
observer.py             # backend only, no UI page
```

Without installed entries on `PATH`, run `python3 observer/ui/serve.py` or `python3 observer/observer.py`. Pass `--home <dir>` for a non-default global directory and `--port <port>` if `8765` is busy. Press `Ctrl+C` to stop the observer — normal instance turns keep running unaffected (if you enabled optional **Jobs** in `serve.py`, stopping `serve.py` interrupts those background jobs).

---

## 7. Group trees (optional)

A **manager** and its **workers** form a group, and managers can nest:

```bash
recruit.py ~/work/team --role worker --group my-project             # worker in my-project's registry
recruit.py ~/work/team/subgroup --parent my-project                 # sub-manager with its own registry
recruit.py ~/work/team/subgroup/w2 --role worker --group subgroup   # worker under subgroup
```

Each manager's own `registry.toml` starts with `scan = false` so workers do not wake until the manager (or user) enables the group — the manager runs `./.aaio/ops.py scan on` in its workspace, or the user clicks the manager row's `Off` switch in the observer:

```bash
cd ~/work/my-project && ./.aaio/ops.py scan on
```

---

## 8. Upgrading deployed instances

Because `recruit.py` copies scripts into each instance at creation time, updating the repository does not change already-deployed instances. After pulling a new version:

```bash
python3 instance/init.py             # refresh global scripts first (watch.py, get_lock.py, entries)
recruit.py --upgrade --all --check  # preview what would change (touches nothing)
recruit.py --upgrade --all          # upgrade the entire tree (or pass a single instance path)
```

- **Restart `watch.py` after `init.py`:** run `watch.py --stop` followed by `watch.py --daemon` so the running watcher picks up the updated copy.
- **Restart the observer too** (`serve.py`, in the terminal where it runs) so the page backend and the **Jobs** executor load the new code.
- **Run `init.py` from the repository path** (as above), not through an installed entry, when a release moves scripts: installed entries point at the old script paths until `init.py` rewrites them. `init.py --check` reports an entry whose script no longer exists.
- **Atomic script replacement:** `runtime/`, `adapter/`, `roster.py`, `ops.py`, and `jobs_client.py` are updated together, with previous versions backed up in `local/upgrade-backup/<timestamp>/`.
- **`IDENTITY.md` is never overwritten:** if the template changed, `IDENTITY.md.new` is placed alongside it and a `budget: 0` notice (`UPGRADE.md`) is dropped into `inbox/` so the instance can merge changes itself on its next wake.
- **Preserved:** workspace files, `HANDOFF.md` and other notes, `inbox/`/`outbox/`/`sent/`, conversation logs, pointers, and `registry.toml` (legacy `inbox/done/` is migrated to `inbox/read/`).
- **Running instances are skipped and reported** (exit code `1`): re-run `--upgrade` once those turns finish.

---

## 9. Switching adapter or config block in place

Switch an existing instance to another coding CLI or config block without recreating its workspace or losing its notes and history:

```bash
recruit.py --switch ~/work/my-project --adapter codex --config config4 --check
recruit.py --switch ~/work/my-project --adapter codex --config config4
recruit.py --switch ~/work/my-project --config config-codex-second   # different block of the same adapter
```

- `--switch` updates one instance at a time (pass `--home <dir>` if needed; otherwise it follows the instance's `local/home`). The target block must exist in `<global dir>/config.toml` and must not be tagged for a different adapter. When changing `--adapter` without `--config`, a block is picked automatically only if exactly one block is tagged for that adapter.
- Running instances are refused (wait for the turn to finish or stop it with `./.aaio/ops.py stop` first).
- Replaced adapter scripts and old quota/hold files are backed up under `local/upgrade-backup/…-switch-…/`. Registration, `IDENTITY.md`, workspace files, notes, `inbox/`/`outbox/`, and event logs stay intact.
- The next wake starts a **new CLI session**; unfinished tasks carry over, while explicitly halted tasks do not restart automatically. Idle instances are not woken by `--switch`. To refresh scripts without changing adapter or config, use `--upgrade`.

---

## 10. Removing and uninstalling

Stop the observer (`Ctrl+C`) and stop `watch.py` (`watch.py --stop`, or `watch.py --stop-all` to interrupt running turns) before uninstalling. Back up anything you want to keep.

```bash
uninstall.py                  # removes this install's six entries; keeps the global dir (rerun init.py to reinstall)
uninstall.py --purge          # also deletes the global dir (prompts for the full path first)
```

- **What `--purge` removes:** recursively deletes the **entire global directory** (`config.toml`, `registry.toml`, scripts, locks, pushed files, observer drafts, and anything else inside it), removes the repo-root `.aaio-home-path` pointer if it points to this home, and removes this install's six entries from `--bin`. **Never store projects or instances inside the global directory.**
- **What stays:** instance directories outside the global directory are never deleted (use `recruit.py --remove <path>` beforehand if you only want to deregister an instance, or remove `<workspace>/.aaio/` manually when retiring it).
- **Custom paths and automation:** pass the original `--home` and `--bin` flags (or run `python3 instance/uninstall.py …` if entries are not on `PATH`). Non-interactive automation can pass `--purge --yes`; the `.aaio-install` marker and path must still match. For legacy installations without a marker, verify the directory and re-run `python3 instance/init.py` first.

---

## 11. Self-checks (optional)

```bash
python3 dev/tests/regress.py                     # 49 end-to-end cases using fake CLI stubs (no real API requests)
python3 -m unittest discover -s dev/tests        # unit tests
python3 dev/adapters/contract/test_contract.py    # event contract consistency
python3 dev/observer/ui/run.py                   # observer frontend DOM & search self-tests (requires Node.js)
```

For manual troubleshooting or fast retry simulations with fake CLIs, use the `AAIO_TEST_*` environment variables (`AAIO_TEST_RETRY_SECONDS`, `AAIO_TEST_NO_NAMESPACE`, `AAIO_TEST_NO_POKE`, `AAIO_TEST_PI_CMD`, `AAIO_TEST_CLAUDE_CMD`, `AAIO_TEST_CODEX_CMD`, `AAIO_TEST_AGY_CMD`); see [Environment knobs for testing and troubleshooting](README.md#environment-knobs-for-testing-and-troubleshooting).
