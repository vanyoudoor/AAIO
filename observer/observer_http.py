#!/usr/bin/env python3
"""observer_http.py — wires the data layer to the routes (stdlib `http.server`, bound to this machine only).

    GET  /api/tree                                  instance tree + a one-line state for each
    GET  /api/instance/<name>/events?after=<seq>     events of the current conversation (incremental, as blocks)
    GET  /api/instance/<name>/preview                the part being generated (only while the log ends with input to the model)
    GET  /api/instance/<name>/inbox                  what is still in inbox/ (bodies + read evidence and wake-log marks)
    GET  /api/instance/<name>/file?name=<file name>  full original of a message file (headers included)
    GET  /api/instance/<name>/context                context use (chars + estimated tokens + anchor)
    GET  /api/registries                             the whole tree's registries + their switches
    POST /api/instance/<name>/send                   {"text": "…", "budget": n, "attachments": [upload ids…]} → written to inbox (with a draft)
    POST /api/instance/<name>/upload?name=<file name>  body = the file as is (≤20 MB) → staging area, returns an upload id
    GET  /api/instance/<name>/uploads                uploads waiting in the staging area
    POST /api/instance/<name>/uploads/<upload id>/delete  withdraw one upload
    GET  /api/instance/<name>/attachment?path=<absolute path>[&download=1]   attachment content (only under this instance's inbox/files/)
    POST /api/instance/<name>/stop                   interrupt this instance's running turn
    POST /api/instance/<name>/fresh                  start a new conversation at this instance's next wake
    GET  /api/files                                  files instances pushed to the user (`ops.py push`): list + total size
    GET  /api/files/<id>                             one file as shown in the overlay (text types with content, up to 200 KB)
    GET  /api/files/<id>/raw[?download=1]            the file content itself (images typed as images, others as a binary stream; download=1 = download)
    POST /api/files/<id>/delete                      delete this one
    POST /api/files/delete-all                       delete all
    POST /api/instance/<name>/seen                   the user opened its conversation: clear its "please take a look"
    POST /api/watch/stop                             stop watch (global pause)
    POST /api/watch/start                            start watch (resident; one switch together with stop)
    GET  /api/instance/<name>/quota                  quota snapshot (local/quota.json written by the adapter; available=false if missing)
    GET  /api/recruit/options                        what the recruit form needs: adapters, config block names, which managers to attach to
    POST /api/instances                              recruit an instance (runs the global dir's recruit.py)
    POST /api/instance/<name>/remove                 {"force": bool} → remove from the registry (files untouched)
    POST /api/instance/<name>/inbox/action           {"name": "<file name>", "action": "delete"|"read"} → delete or mark read
    POST /api/instance/<name>/switch                 {"config": "<block name>"} → switch the instance's config (runs recruit.py --switch)

`GET /` is the front-end page, decided by the `page` path given at start (see `serve()`); without one, a placeholder note.

Bound only to `127.0.0.1`, no authentication (a local tool). Errors are always JSON: 404 name not in the tree, 400 bad
parameters/body, 500 anything else. Requests are not logged (stay quiet).
"""
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from observer_data import DEFAULT_BUDGET, Backend, NotFound

# ── knobs ─────────────────────────────────────────────────────────────

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY = 1 << 20                  # request body cap (1 MB)
EVENTS_PATH = re.compile(r"^/api/instance/([^/]+)/events$")
PREVIEW_PATH = re.compile(r"^/api/instance/([^/]+)/preview$")
INBOX_PATH = re.compile(r"^/api/instance/([^/]+)/inbox$")
CONTEXT_PATH = re.compile(r"^/api/instance/([^/]+)/context$")
FILE_PATH = re.compile(r"^/api/instance/([^/]+)/file$")
SEND_PATH = re.compile(r"^/api/instance/([^/]+)/send$")
STOP_PATH = re.compile(r"^/api/instance/([^/]+)/stop$")
FRESH_PATH = re.compile(r"^/api/instance/([^/]+)/fresh$")
SEEN_PATH = re.compile(r"^/api/instance/([^/]+)/seen$")
QUOTA_PATH = re.compile(r"^/api/instance/([^/]+)/quota$")
REMOVE_PATH = re.compile(r"^/api/instance/([^/]+)/remove$")
INBOX_ACTION_PATH = re.compile(r"^/api/instance/([^/]+)/inbox/action$")
SWITCH_PATH = re.compile(r"^/api/instance/([^/]+)/switch$")
UPLOAD_PATH = re.compile(r"^/api/instance/([^/]+)/upload$")                  # attachments: request body = the file as is
UPLOADS_PATH = re.compile(r"^/api/instance/([^/]+)/uploads$")
UPLOAD_DELETE_PATH = re.compile(r"^/api/instance/([^/]+)/uploads/([^/]+)/delete$")
ATTACHMENT_PATH = re.compile(r"^/api/instance/([^/]+)/attachment$")
PUSHED_PATH = re.compile(r"^/api/files/([^/]+)$")
PUSHED_RAW_PATH = re.compile(r"^/api/files/([^/]+)/raw$")
PUSHED_DELETE_PATH = re.compile(r"^/api/files/([^/]+)/delete$")
RAW_CHUNK = 256 * 1024              # how much to read at a time when sending file content
PLACEHOLDER = """<!doctype html>
<meta charset="utf-8"><title>Observer</title>
<h1>The observer backend is running</h1>
<p>No front-end page was given. These endpoints can be called directly:</p>
<ul>
  <li><a href="/api/tree">/api/tree</a></li>
  <li>/api/instance/&lt;name&gt;/events?after=0</li>
  <li>/api/instance/&lt;name&gt;/preview</li>
  <li>/api/instance/&lt;name&gt;/inbox</li>
  <li>/api/instance/&lt;name&gt;/context</li>
  <li>/api/instance/&lt;name&gt;/file?name=&lt;file name&gt; (full original, headers included)</li>
  <li>POST /api/instance/&lt;name&gt;/send {"text": "…", "budget": n}</li>
  <li>POST /api/instance/&lt;name&gt;/stop (interrupt its running turn)</li>
  <li>POST /api/instance/&lt;name&gt;/fresh (start a new conversation at its next wake)</li>
  <li>POST /api/watch/stop (stop watch: global pause)</li>
  <li>POST /api/watch/start (start watch: keeps scanning the whole tree)</li>
  <li>GET /api/registries (the whole tree's registries and switches)</li>
  <li>POST /api/registry/scan {"path": "…", "scan": true} (turn one registry on/off)</li>
</ul>
"""


class QuietServer(ThreadingHTTPServer):
    """The other side hanging up first (page closed, switched away, request cancelled) is not an error: no screenful of traceback on stderr.

    We are still writing back when the connection disappears halfway, raising `BrokenPipeError` / `ConnectionResetError`;
    nothing is broken and there is nothing to fix. Other exceptions are still printed.
    """

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    """Routes. `backend` is bound in by `serve()`."""

    backend = None
    page = None                     # path of the front-end page; None (or a missing file) = return the placeholder note below
    server_version = "aaio-observer"

    def log_message(self, fmt, *args):      # by default every request is logged to stderr; stay quiet here
        return

    def _send(self, code: int, payload, content_type: str = "application/json; charset=utf-8") -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, meta: dict, path, mime: str, download: bool) -> None:
        """Send the content of a pushed file (the only endpoint that does not return JSON).

        Pushed content is model output and **untrusted**, and this server has no auth and has endpoints that change
        things, so the browser must never run it as a web page: only images get an image type (shown via `<img>` in the
        page), everything else is `application/octet-stream`; plus `nosniff` (no type guessing) and `sandbox` (opening
        this URL directly cannot run scripts either). Non-images, or download requests, get `attachment` so the browser saves them.
        A pushed file never changes and ids are never reused, so browsers cache long; a phone need not download it again.
        """
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; style-src 'unsafe-inline'")
        self.send_header("Cache-Control", "private, max-age=31536000, immutable")
        if download or not mime.startswith("image/"):
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(meta["name"], safe=""))
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(RAW_CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _fail(self, code: int, message) -> None:
        self._send(code, {"ok": False, "error": str(message)})

    def _send_page(self) -> None:
        """`GET /`: with `page`, **read it fresh every time** (page edits take effect on reload); otherwise return the placeholder note."""
        if self.page is not None and self.page.is_file():
            try:
                return self._send(200, self.page.read_bytes(), "text/html; charset=utf-8")
            except OSError as e:
                return self._fail(500, f"cannot read page {self.page}: {e}")
        return self._send(200, PLACEHOLDER.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/":
                return self._send_page()
            if parsed.path == "/api/tree":
                return self._send(200, self.backend.tree())
            if parsed.path == "/api/registries":
                return self._send(200, self.backend.registries())
            if parsed.path == "/api/files":
                return self._send(200, self.backend.files())
            if parsed.path == "/api/recruit/options":
                return self._send(200, self.backend.recruit_options())
            match = QUOTA_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.quota(unquote(match.group(1))))
            match = UPLOADS_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.uploads(unquote(match.group(1))))
            match = ATTACHMENT_PATH.match(parsed.path)
            if match:
                meta, path, mime = self.backend.attachment(unquote(match.group(1)),
                                                           (query.get("path") or [""])[0])
                return self._send_file(meta, path, mime, (query.get("download") or [""])[0] == "1")
            match = PUSHED_RAW_PATH.match(parsed.path)
            if match:
                meta, path, mime = self.backend.pushed_raw(unquote(match.group(1)))
                return self._send_file(meta, path, mime, (query.get("download") or [""])[0] == "1")
            match = PUSHED_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.pushed(unquote(match.group(1))))
            match = EVENTS_PATH.match(parsed.path)
            if match:
                after = int((query.get("after") or ["0"])[0])
                return self._send(200, self.backend.events(unquote(match.group(1)), after))
            match = PREVIEW_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.preview(unquote(match.group(1))))
            match = INBOX_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.inbox(unquote(match.group(1))))
            match = CONTEXT_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.context(unquote(match.group(1))))
            match = FILE_PATH.match(parsed.path)
            if match:
                # `name` is already decoded by parse_qs; the data layer judges empty/odd names invalid
                return self._send(200, self.backend.file(unquote(match.group(1)),
                                                         (query.get("name") or [""])[0]))
            return self._fail(404, f"no such path: {parsed.path}")
        except NotFound as e:
            return self._fail(404, e)
        except (ValueError, TypeError) as e:
            return self._fail(400, f"bad parameters: {e}")
        except Exception as e:                      # anything else is the backend's own error
            return self._fail(500, f"{type(e).__name__}: {e}")

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            match = UPLOAD_PATH.match(parsed.path)
            if match:                                   # attachment upload: the body is the file itself, not JSON
                filename = (parse_qs(parsed.query).get("name") or [""])[0]
                try:
                    return self._send(200, self.backend.upload(unquote(match.group(1)), filename,
                                                               self.rfile, length))
                except ValueError:
                    self.close_connection = True        # unread body is left on the connection; do not reuse it
                    raise
            if length > MAX_BODY:
                return self._fail(400, "request body too large")
            # Keep other web pages from mutating local state with preflight-free form requests.
            if self.headers.get_content_type() != "application/json":
                return self._fail(400, "JSON requests only (Content-Type: application/json)")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return self._fail(400, "request body is not JSON")
            if not isinstance(payload, dict):
                return self._fail(400, "request body must be an object")
            if parsed.path in ("/api/jobs/start", "/api/jobs/stop"):
                return self._send(200, self.backend.toggle_jobs(parsed.path.endswith("/start")))
            if parsed.path == "/api/watch/stop":
                return self._send(200, self.backend.stop_watch())
            if parsed.path == "/api/watch/start":
                return self._send(200, self.backend.start_watch())
            if parsed.path == "/api/registry/scan":
                path, scan = payload.get("path"), payload.get("scan")
                if not isinstance(path, str) or not isinstance(scan, bool):
                    return self._fail(400, "expected {\"path\": \"…\", \"scan\": true|false}")
                return self._send(200, self.backend.set_scan(path, scan))
            match = STOP_PATH.match(parsed.path)
            if match:
                with_jobs = payload.get("jobs", False)
                if not isinstance(with_jobs, bool):
                    return self._fail(400, "jobs must be true or false")
                name = unquote(match.group(1))
                return self._send(200, self.backend.stop_instance(name, with_jobs=True) if with_jobs
                                  else self.backend.stop_instance(name))
            match = FRESH_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.fresh_instance(unquote(match.group(1))))
            if parsed.path == "/api/files/delete-all":
                return self._send(200, self.backend.delete_all_files())
            match = PUSHED_DELETE_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.delete_file(unquote(match.group(1))))
            match = SEEN_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.seen(unquote(match.group(1))))
            if parsed.path == "/api/instances":
                return self._send(200, self.backend.recruit(payload))
            match = REMOVE_PATH.match(parsed.path)
            if match:
                force = payload.get("force", False)
                if not isinstance(force, bool):
                    return self._fail(400, "force must be true or false")
                return self._send(200, self.backend.remove(unquote(match.group(1)), force))
            match = INBOX_ACTION_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.inbox_action(unquote(match.group(1)),
                                                                 payload.get("name"),
                                                                 payload.get("action")))
            match = SWITCH_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.switch_config(unquote(match.group(1)),
                                                                  payload.get("config")))
            match = SEND_PATH.match(parsed.path)
            if match:
                wake = payload.get("wake", True)
                if not isinstance(wake, bool):
                    return self._fail(400, "wake must be true or false")
                return self._send(200, self.backend.send(unquote(match.group(1)),
                                                         payload.get("text"),
                                                         payload.get("budget", DEFAULT_BUDGET),
                                                         wake, payload.get("attachments")))
            match = UPLOAD_DELETE_PATH.match(parsed.path)
            if match:
                return self._send(200, self.backend.delete_upload(unquote(match.group(1)),
                                                                  unquote(match.group(2))))
            return self._fail(404, f"no such path: {parsed.path}")
        except NotFound as e:
            return self._fail(404, e)
        except ValueError as e:
            return self._fail(400, e)
        except Exception as e:
            return self._fail(500, f"{type(e).__name__}: {e}")


def serve(home, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, page=None, jobs=None):
    """Start a server (non-blocking). `port=0` lets the system pick one (for tests).

    `page` is the path of the front-end page: with it, `GET /` reads that file fresh every time (page edits need no
    restart); without it (or if the file is missing), the placeholder note. **This is how front end and implementation
    are kept apart**: whoever starts the server says where the page lives (observer/ui passes its own page.html); no path is hard-coded here.
    """
    handler = type("BoundHandler", (Handler,),
                   {"backend": Backend(home, jobs=jobs), "page": Path(page) if page else None})
    return QuietServer((host, port), handler)
