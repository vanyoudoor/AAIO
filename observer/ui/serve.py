#!/usr/bin/env python3
"""serve.py [--home <global dir>] [--port <port>] [--page <file>] — start the backend, by default with this dir's page.html.

The same as `observer/observer.py` with one extra default: without `--page` it uses the `page.html` in **this dir**,
so one command from anywhere shows this front end:

    ./observer/ui/serve.py --home ~/.aaio-home
    ./observer/ui/serve.py --home /tmp/trial-home --port 8765

There is only one backend implementation (`observer/observer_data.py`, `observer_http.py`, entry `observer/observer.py`);
no copy here: it just parses the arguments and hands them to the observer's server start. Edit `page.html` and reload
the browser, no restart (the backend reads it fresh). Arguments are shaped like `observer.py`'s; **the "usage" line on misuse names `serve.py` itself**.
"""
import sys
if sys.version_info < (3, 11):   # run straight from the repo with a too-old system python3: say so plainly
    sys.exit("needs Python 3.11+ (it uses tomllib): use the entry init installed (e.g. `serve.py`), or `python3.11+ <this script>`.")
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]                       # repo root
sys.path.insert(0, str(ROOT / "observer"))

import observer         # noqa: E402   (the entry in observer/: DEFAULT_HOME / run_server)
from jobs import Executor
import observer_http    # noqa: E402   (default port)

DEFAULT_PAGE = HERE / "page.html"
USAGE = "serve.py [--home <dir>] [--port <port>] [--page <file>]"
HELP = f"""usage: {USAGE}

Start the observer: the web page plus its backend, and the host for optional background Jobs.
Open the printed address in a browser; closing the browser stops nothing, Ctrl+C here stops the observer (and
interrupts any Jobs it runs). Instances keep working without it.

  --home <dir>      global directory to show (default: the same one init.py would pick)
  --port <port>     port on 127.0.0.1 (default 8765; 0 = any free port)
  --page <file>     serve another page instead of observer/ui/page.html
  -h, --help        show this help

It only listens on 127.0.0.1 and has no login: from another machine use an SSH tunnel, e.g.
  ssh -L 8765:127.0.0.1:8765 <host>
"""


def main(argv: list) -> int:
    opts, pos = observer.parse_args(argv, value_opts=("--home", "--port", "--page"), usage=USAGE, help_text=HELP)
    if pos:
        sys.exit(observer._die(f"extra arguments: {' '.join(pos)}", USAGE))
    home = (Path(opts["--home"]).expanduser().resolve() if "--home" in opts
            else observer.DEFAULT_HOME)
    port = observer_http.DEFAULT_PORT
    if "--port" in opts:
        try:
            port = int(opts["--port"])
        except ValueError:
            sys.exit(observer._die(f"--port needs an integer: {opts['--port']}", USAGE))
    page = (Path(opts["--page"]).expanduser().resolve() if "--page" in opts
            else DEFAULT_PAGE)
    return observer.run_server(home, port, page, jobs=Executor(home))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
