# Set up AAIO with a coding assistant

This guide is for the assistant. AAIO is not a model or a coding CLI itself — it gives an existing coding CLI (Claude Code, Codex, `pi`, or experimental Antigravity) a long-lived **instance** (a workspace folder plus `.aaio/` for identity, inbox/outbox, notes, and logs), connects its CLI through a runtime, and lets the user monitor and message it in the local **observer** web UI.

The goal is **one working instance that answers one message**, not a running team. Work in stages and show the user where you stop.

## 1. Agree on the plan

- Confirm the target machine (Linux, WSL, or macOS), a persistent checkout or extracted ZIP location, and a **new, empty workspace** outside the checkout. The folder name becomes the instance's name. Use `~/aaio-demo` for the examples below.
- Ask which installed coding CLI and model to use: Claude Code (`claude`), Codex (`codex`), `pi`, or experimental Antigravity (`agy`) — using that CLI's own login (API key, local model, or eligible subscription). Explain that unattended turns can use API credits or subscription quota and execute commands with the user's privileges. A workspace is **not** a sandbox; recommend a disposable account or container for untrusted tasks.
- Get explicit permission before cloning, installing software, editing files, starting services, or sending a paid request. Never use `sudo` by default. Have the user complete any interactive CLI sign-in themselves.
- Check for an existing installation: inspect `AAIO_HOME`, the checkout's `.aaio-home-path` pointer, `~/.aaio-home`, conflicting command names in `~/.local/bin` (`init.py`, `recruit.py`, `watch.py`, `uninstall.py`, `observer.py`, `serve.py`), and any listener on port `8765`. If any are present, **end this turn before installing**. Report the conflict and ask whether to reuse or isolate. Even a different `--bin`, `--home` or `--port` needs separate approval; general installation permission does not cover it. **Starting `watch.py` can wake every enabled instance in that registry.** Do not restart an existing service or alter other instances' settings.

## 2. Check prerequisites

Run from the root of the user's chosen checkout (works for both a Git clone and an extracted ZIP without execute permissions). Keep the checkout in place after installation, because the installed entries point back to it.

```sh
python3 --version
python3 instance/init.py --check --bin "$HOME/.local/bin"
command -v pi                 # or claude, codex, agy
python3 -c 'import socket; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", 8765)); s.listen(); s.close()'
```

**Stop before installing if you see `Installation blocked`, the chosen CLI is unavailable or the port check fails.** Ask the user how to resolve the blocker. A missing `ss` or `netstat` command does not mean the port is free.

- Requires Python 3.11 or newer (`init.py` automatically searches for a 3.11+ interpreter if default `python3` is older; otherwise use an installed interpreter such as `python3.12`).
- Missing global directory files before installation and missing *unselected* CLIs are expected.
- On Linux, `unshare` (PID namespaces) improves subprocess cleanup on interruption or timeout; without it, or on macOS, cleanup is best effort. On WSL, keep the global directory on the Linux filesystem rather than a Windows mount.
- If the selected coding CLI is missing, offer its official installation instructions. For `pi` with Node.js 22.19.0+ and npm, the install command is `npm install -g @earendil-works/pi-coding-agent`. Confirm that the selected CLI works on its own before continuing.

## 3. Install and create one instance

For a fresh install at the standard locations:

```sh
python3 instance/init.py
export PATH="$HOME/.local/bin:$PATH"
```

Check the paths reported by `init.py` (it installs executable scripts into the global directory and six entries into `~/.local/bin`). If the paths differ from the defaults, or if you are isolating with `--home`/`--bin`, follow [Deployment guide](../DEPLOY.md) instead of guessing.

For a fresh `pi` install, `<global dir>/config.toml` already enables `[config1]`. For a different coding CLI, uncomment the matching example block in `<global dir>/config.toml` (or copy it from the repository's [config.toml](../config.toml) template) as an enabled, uniquely numbered block. Review permission defaults with the user first. Set the requested model in that block, or leave it empty to use the CLI's default.

Run **one** command matching the chosen adapter and enabled block number:

```sh
recruit.py ~/aaio-demo --adapter pi --config 1
# Alternatively: recruit.py ~/aaio-demo --adapter claude --config 3
# Alternatively: recruit.py ~/aaio-demo --adapter codex --config 4
# Alternatively: recruit.py ~/aaio-demo --adapter agy --config 6
```

Confirm that `recruit.py` reports the intended adapter and config block. Keep the workspace's `.aaio/` directory out of version control.

## 4. Start and verify

With permission, run:

```sh
watch.py --daemon
watch.py --status
serve.py
```

(If isolating with a custom `--home` without `AAIO_HOME`, pass `<global dir>/registry.toml` to `watch.py` and `--home <dir>` to `serve.py`; pass `--port <port>` to `serve.py` if `8765` is in use.)

`serve.py` stays in the foreground — run it in a dedicated terminal and leave it open. Open <http://127.0.0.1:8765> on that machine; for a remote host use an SSH tunnel, never a public bind. Verify the **Instances** sidebar shows **aaio-demo** at the expected path (HTTP 200 alone is not proof). Select it and ask the user to send:

> Reply with “ready” and your role. Do not change the project or recruit anyone.

Confirm a **Wake**, the actual reply, and a completed turn. Without a browser, have the user send the message from their browser, then run:

```sh
~/aaio-demo/.aaio/ops.py logs aaio-demo -n 1
~/aaio-demo/.aaio/roster.py
```

Look for `wake:` and the reply in the logs, then `done` or `idle` in the roster. If still running, wait and check again. Replies to the user appear in the event log, not in `outbox/`. Use these commands rather than dumping internal files or the database.

If the turn fails, check `watch.py --status`, the **Root** scan switch, the selected coding CLI, and any error shown in the observer. Do not send repeated test messages or loosen permissions to work around an error.

Report the checkout path, installed paths, workspace, adapter/model, observer URL, and what you actually verified. To pause new wakes globally, run `watch.py --stop` (running turns finish; `watch.py --stop-all` also interrupts running turns). `Ctrl+C` in the observer terminal stops the web UI (normal instance turns keep running; optional background **Jobs** hosted by `serve.py`, if enabled, stop when `serve.py` exits). For switching tools or uninstalling later, see [Deployment guide](../DEPLOY.md#9-switching-adapter-or-config-block-in-place). Leave both services in the state the user requested.
