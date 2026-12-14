#!/usr/bin/env python3
"""observer.py [--home <global dir>] [--port <port>] — ② the observer (backend).

Starts a small server bound only to `127.0.0.1` that serves the instance tree, states, the current conversation (as
blocks), the part being generated, `inbox/` snapshots and context use, and accepts "send a message". The front-end page
is a **second step**: the backend can be tested without it (`tests/test_observer_data.py`, HTTP layer included).

    ./observer.py                  # http://127.0.0.1:8765
    ./observer.py --port 9000
    ./observer.py --home /path/to/home
    ./observer.py --page /path/to/page.html   # give it a front-end page; without one it returns a placeholder note

(`observer/ui/serve.py` passes in its own `page.html`; the front end lives in `observer/ui/`.)

The observer only reads the disk + writes inbox (keeping its own drafts); it never drives instances; instances still do not know whether it is there.
"""
import sys
if sys.version_info < (3, 11):   # run straight from the repo with a too-old system python3: say so plainly
    sys.exit("needs Python 3.11+ (it uses tomllib): use the entry init installed (e.g. `observer.py`), or `python3.11+ <this script>`.")
import errno
import os
import signal
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import observer_http  # noqa: E402   (implementation in observer/)

# ── knobs ─────────────────────────────────────────────────────────────

HOME_ENV = "AAIO_HOME"      # overrides the global dir: takes precedence over the pointer below
HOME_POINTER = Path(__file__).resolve().parent.parent / ".aaio-home-path"
                                # repo root: one line = the global dir init chose (written only on automatic choice)


def default_home() -> Path:
    """Default global dir: `AAIO_HOME` → the repo-root pointer file → `~/.aaio-home`."""
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env).expanduser()
    try:
        text = HOME_POINTER.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return Path(text).expanduser() if text else Path.home() / ".aaio-home"


DEFAULT_HOME = default_home()
START_TEXT = "observer backend: http://{host}:{port}/   (Ctrl+C stops)"


# ── command line ───────────────────────────────────────────────────────────

USAGE = "observer.py [--home <dir>] [--port <port>] [--page <file>]"

HELP = f"""usage: {USAGE}

The observer's HTTP backend alone (JSON API; see observer/PROTOCOL.md). For the web page use serve.py instead.

  --home <dir>      global directory to show (default: the same one init.py would pick)
  --port <port>     port on 127.0.0.1 (default 8765; 0 = any free port)
  --page <file>     also serve this HTML file at /
  -h, --help        show this help

It only listens on 127.0.0.1 and has no login: reach it from another machine through an SSH tunnel.
"""


def _die(msg: str, usage: str = USAGE) -> int:
    """One line of reason + one line of usage; exit 2."""
    print(msg, file=sys.stderr)
    print(f"usage: {usage}", file=sys.stderr)
    return 2


def parse_args(argv: list, value_opts=(), flag_opts=(), usage: str = USAGE, help_text: str | None = None):
    """Shared parsing (argv without the program name): returns (options, positional args).
    Accepts -h/--help (print usage, exit 0); unknown options / missing values / repeats all give one usage line and exit 2."""
    opts, pos, i = {}, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(help_text or usage)
            sys.exit(0)
        elif a in flag_opts:
            if a in opts:
                sys.exit(_die(f"{a} given more than once", usage))
            opts[a] = True
            i += 1
        elif a in value_opts:
            if a in opts:
                sys.exit(_die(f"{a} given more than once", usage))
            if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                sys.exit(_die(f"{a} needs a value", usage))
            opts[a] = argv[i + 1]
            i += 2
        elif a.startswith("-") and a != "-":
            sys.exit(_die(f"unknown option: {a}", usage))
        else:
            pos.append(a)
            i += 1
    return opts, pos


def run_server(home: Path, port: int, page, jobs=None) -> int:
    """Start the server, report where it listens, run until Ctrl+C. observer.py and ui/serve.py both come here (one way to start)."""
    if not 0 <= port <= 65535:
        print("--port must be between 0 and 65535.", file=sys.stderr)
        return 2
    try:
        server = observer_http.serve(home, port=port, page=page, jobs=jobs)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        print(f"Observer not started: {observer_http.DEFAULT_HOST}:{port} is already in use. "
              "Check the existing service or choose another --port (0 for a free port).", file=sys.stderr)
        return 1
    host, real_port = server.server_address[:2]
    print(START_TEXT.format(host=host, port=real_port), flush=True)
    def on_term(_sig, _frame):
        raise KeyboardInterrupt

    old_term = signal.signal(signal.SIGTERM, on_term) if jobs is not None else None
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if jobs is not None:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)  # do not cut the cleanup short while stopping
        try:
            if jobs is not None:
                jobs.stop()
        finally:
            server.server_close()
            if old_term is not None:
                signal.signal(signal.SIGTERM, old_term)
    return 0


def main(argv: list) -> int:
    opts, pos = parse_args(argv, value_opts=("--home", "--port", "--page"), help_text=HELP)
    if pos:
        sys.exit(_die(f"extra arguments: {' '.join(pos)}"))
    home = Path(opts["--home"]).expanduser().resolve() if "--home" in opts else DEFAULT_HOME
    port = observer_http.DEFAULT_PORT
    if "--port" in opts:
        try:
            port = int(opts["--port"])
        except ValueError:
            sys.exit(_die(f"--port needs an integer: {opts['--port']}"))
    page = Path(opts["--page"]).expanduser().resolve() if "--page" in opts else None
    return run_server(home, port, page)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
