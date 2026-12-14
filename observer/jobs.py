#!/usr/bin/env python3
"""Background executor started and stopped with serve's switch (uses no model turns, never touches instance balances)."""
import ctypes
import json
import os
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent      # jobs_client lives in instance/runtime/, recruit in instance/
sys.path[:0] = [str(_REPO / "instance" / "runtime"), str(_REPO / "instance")]

from jobs_client import MAX_PACKET, OFF, address
from recruit import tree_instances

ACTIVE = ('queued', 'running', 'stopping')
TERMINAL = ('done', 'failed', 'cancelled', 'interrupted')
MAX_QUEUED = 64
HISTORY = 50                        # most records one list returns; records on disk are never deleted


def proc_cmdline(pid) -> str:
    """Command line of process `pid` (to tell "is this pid still ours"). Raises OSError if unreadable / gone.

    On Linux read `/proc/<pid>/cmdline` (arguments separated by NUL); on systems without `/proc` (macOS) ask
    `ps -ww -o command=` (separated by spaces). Callers only do substring checks, so both separators work.
    """
    pid = int(pid)
    if sys.platform.startswith("linux"):
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace")
    try:
        out = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                             capture_output=True, timeout=5)
    except subprocess.SubprocessError as e:
        raise OSError(str(e)) from e
    text = out.stdout.decode("utf-8", "replace").strip()
    if out.returncode != 0 or not text:
        raise ProcessLookupError(pid)
    return text


NO_PROC = not sys.platform.startswith("linux")   # no /proc, PID namespaces or subreaper (macOS)


def _ps_rows() -> list:
    """[(pid, ppid, start time)] from one `ps -axo`; empty list if it cannot be asked."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart="], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2].strip()))
    return rows


def tree_snapshot(roots) -> dict:
    """All descendants of `roots` → start time (excluding roots themselves and this process).

    Fallback outside Linux: without a PID namespace, grandchildren in their own session are not in the
    process group, so record them by ppid while their parents still exist; the start time tells whether a pid was reused.
    """
    kids: dict = {}
    for pid, ppid, start in _ps_rows():
        kids.setdefault(ppid, []).append((pid, start))
    found: dict = {}
    todo = [int(r) for r in roots]
    me = os.getpid()
    while todo:
        for pid, start in kids.get(todo.pop(), ()):
            if pid not in found and pid != me:
                found[pid] = start
                todo.append(pid)
    return found


def kill_snapshot(snap: dict) -> None:
    """SIGKILL each process in a `tree_snapshot`; skip those whose start time differs (pid reused)."""
    if not snap:
        return
    now = {pid: start for pid, _, start in _ps_rows()}
    for pid, start in snap.items():
        if now.get(pid) == start:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def atomic(path: Path, text: str):
    tmp = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def poke(home: Path):
    if os.environ.get('AAIO_TEST_NO_POKE'):
        return
    try:
        pid = int((home / 'watch.pid').read_text())
        if 'watch.py' in proc_cmdline(pid):
            os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError):
        pass


def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k not in ('command', 'cwd', 'notified', 'instance')}


def peer_uid(sock) -> int:
    """Which system user is on the other end. Linux uses SO_PEERCRED; macOS uses LOCAL_PEERCRED."""
    if hasattr(socket, 'SO_PEERCRED'):
        _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return uid
    # SOL_LOCAL = 0, LOCAL_PEERCRED = 1; returns struct xucred { u_int cr_version; uid_t cr_uid; ... }
    raw = sock.getsockopt(0, 1, 76)
    return struct.unpack_from('II', raw)[1]


class Server(socketserver.ThreadingUnixStreamServer):
    """On Linux an abstract socket, no file; elsewhere a file (see `jobs_client.address`):
    before binding, remove an old file nobody listens on (left by a killed serve); if someone is listening, fail as before; remove it on close."""
    daemon_threads = True

    def server_bind(self):
        path = self.server_address
        if isinstance(path, str) and not path.startswith('\0') and os.path.exists(path):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(1)
                probe.connect(path)
            except OSError:
                os.unlink(path)                 # nobody listening: left over from last time
            else:
                raise OSError(f'{path} already has an executor listening')
            finally:
                probe.close()
        super().server_bind()
        self._bound_file = isinstance(path, str) and not path.startswith('\0')
        if self._bound_file:
            os.chmod(path, 0o600)               # only this user may connect (and peer_uid is checked after connecting)

    def server_close(self):
        super().server_close()
        if getattr(self, '_bound_file', False):
            try:
                os.unlink(self.server_address)
            except OSError:
                pass


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(4)
        try:
            if peer_uid(self.request) != os.geteuid():
                raise ValueError('the background executor only accepts requests from the current system user')
            data = self.rfile.readline(MAX_PACKET + 1)
            if len(data) > MAX_PACKET:
                raise ValueError('job request too long')
            req = json.loads(data)
            if not isinstance(req, dict):
                raise ValueError('job request is not an object')
            result = self.server.executor.handle(req)
        except (OSError, ValueError) as e:
            result = {'ok': False, 'error': str(e)}
        try:
            wire = json.dumps(result, ensure_ascii=False).encode() + b'\n'
            self.wfile.write(wire)
        except OSError:
            pass


class Executor:
    """One listener and one worker slot per global directory. The listener only exists while the user has serve's Jobs switch on."""
    def __init__(self, home: Path):
        self.home = home.resolve()
        self.directory = self.home / 'jobs'
        self.lifecycle = threading.Lock()
        self.cv = threading.Condition()
        self.jobs = {}
        self.inhibited = set()
        self.running = False
        self.server = self.listener = self.worker = None
        self.current_id = self.proc = None

    def save(self, job):
        atomic(self.directory / (job['id'] + '.json'), json.dumps(job, ensure_ascii=False))

    def notify(self, job):
        if job.get('notified'):
            return
        inst = Path(job['instance'])
        if not (inst / 'IDENTITY.md').is_file():
            return
        inbox = inst / 'inbox'
        inbox.mkdir(exist_ok=True)
        name = f"job-{job['id']}.md"
        budget = int(job['state'] in ('done', 'failed'))
        state = {'done': 'done', 'failed': 'failed', 'cancelled': 'cancelled', 'interrupted': 'interrupted'}[job['state']]
        if not any((p / name).is_file() for p in (inbox, inbox / 'read', inbox / 'done')):
            code = job.get('exit_code')
            detail = f'Exit code: {code}\n' if code is not None else ''
            if job.get('error'):
                detail += f"Exception: {job['error']}\n"
            text = (f"to: {job['owner']}\nfrom: @jobs\nbudget: {budget}\ntype: note\n"
                    f"\nBackground job {state}: {job['description']}\nJob: {job['id']}\n"
                    f"{detail}Log: {job['log']}\n")
            atomic(inbox / name, text)
        job['notified'] = True
        self.save(job)
        if budget:
            poke(self.home)          # the watch/scan switches still govern waking; the budget ledger is not touched

    def finish(self, job, state, code=None, error=None):
        job.update(state=state, exit_code=code, error=error, ended_at=time.time(), notified=False)
        try:
            self.save(job)
            self.notify(job)
        except OSError as e:
            print(f"jobs: {job['id']} state/receipt not fully written: {e}", file=sys.stderr, flush=True)

    def recover(self):
        self.jobs = {}
        for path in self.directory.glob('*.json'):
            try:
                job = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(job, dict) or path.stem != job.get('id') or job.get('state') not in ACTIVE + TERMINAL:
                    continue
                self.jobs[job['id']] = job
                if job['state'] in ACTIVE:
                    self.finish(job, 'interrupted')       # serve exited abnormally last time; do not rerun commands that may have side effects
                elif not job.get('notified'):
                    self.notify(job)
            except (OSError, ValueError, KeyError) as e:
                print(f'jobs: cannot recover {path.name}: {e}', file=sys.stderr, flush=True)

    def start(self) -> dict:
        with self.lifecycle:
            if self.running:
                return {'ok': True, 'running': True}
            try:
                self.directory.mkdir(exist_ok=True)
                self.server = Server(address(self.home), Handler)
            except OSError as e:
                return {'ok': False, 'error': f'cannot start the background executor (perhaps another serve manages it): {e}'}
            self.server.executor = self
            with self.cv:
                self.recover()
                self.running = True
            self.listener = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .15}, daemon=True)
            self.worker = threading.Thread(target=self.loop, daemon=True)
            self.listener.start()
            self.worker.start()
            return {'ok': True, 'running': True}

    def stop(self) -> dict:
        with self.lifecycle:
            with self.cv:
                if not self.running:
                    return {'ok': True, 'running': False}
                self.running = False
                self.cancel([j for j in self.jobs.values() if j['state'] in ACTIVE])
                self.cv.notify_all()
            self.server.shutdown()
            self.server.server_close()
            self.worker.join()
            return {'ok': True, 'running': False}

    def block(self, inst, enabled):
        with self.cv:
            if enabled:
                self.inhibited.add(str(inst.resolve()))
            else:
                self.inhibited.discard(str(inst.resolve()))

    def snapshot(self):
        with self.cv:
            owners = {}
            for j in self.jobs.values():
                if j['state'] in ACTIVE:
                    owners.setdefault(j['instance'], []).append({'state': j['state'], 'description': j['description']})
            return self.running, owners

    def cancel(self, messages):
        """Holding cv: queued jobs finish at once; running ones get an interrupted mark first, then the guard process gets a stop signal."""
        count = 0
        for job in messages:
            if job['state'] == 'queued':
                self.finish(job, 'cancelled')
            elif job['state'] == 'running':
                if self.proc is not None and self.proc.poll() is not None:
                    continue                    # already ended by itself; reported as a natural end
                job['state'] = 'stopping'
                try:
                    self.save(job)
                except OSError as e:
                    print(f"jobs: cannot record the cancellation of {job['id']}: {e}", file=sys.stderr, flush=True)
                if self.current_id == job['id'] and self.proc is not None:
                    self.proc.terminate()
            count += 1
        return count

    def handle(self, req):
        inst = str(Path(req.get('instance') or '').resolve())
        action = req.get('action')
        with self.cv:
            if not self.running:
                return {'ok': False, 'error': OFF}
            owned = [j for j in self.jobs.values() if j['instance'] == inst]
            if action == 'list':
                active = sorted((j for j in owned if j['state'] in ACTIVE), key=lambda j: j['created_at'])
                history = sorted((j for j in owned if j['state'] in TERMINAL), key=lambda j: j['created_at'], reverse=True)
                if req.get('all'):
                    raw_limit = req.get('limit')
                    if raw_limit is None:
                        cap = HISTORY
                    elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 0:
                        raise ValueError('limit must be a non-negative integer')
                    else:
                        cap = min(raw_limit, HISTORY)
                    # Response limit matches the client; active jobs are never cut, history fills up to the limit.
                    items = active + history[:max(0, min(cap, HISTORY - len(active)))]
                else:
                    items = active
                return {'ok': True, 'jobs': [public(j) for j in items], 'finished': len(history)}
            if action in ('status', 'stop'):
                ident = req.get('id')
                if action == 'stop' and ident == '--all':
                    return {'ok': True, 'stopped': self.cancel([j for j in owned if j['state'] in ACTIVE])}
                job = next((j for j in owned if j['id'] == ident), None)
                if job is None:
                    return {'ok': False, 'error': 'no such background job belonging to this instance'}
                if action == 'status':
                    return {'ok': True, 'job': public(job)}
                return {'ok': True, 'stopped': self.cancel([job]) if job['state'] in ACTIVE else 0}
            if action != 'submit':
                raise ValueError('unknown background action')
            cmd, desc = req.get('command'), req.get('description')
            if not isinstance(cmd, str) or not isinstance(desc, str):
                raise ValueError('command and description must both be strings')
            if inst in self.inhibited:
                return {'ok': False, 'error': 'the user is stopping this instance and its jobs; no new jobs accepted for now'}
            if sum(j['state'] in ACTIVE for j in self.jobs.values()) >= MAX_QUEUED:
                return {'ok': False, 'error': 'the background queue is full'}
            owner = next((name for name, p in tree_instances(self.home) if str(p.resolve()) == inst), None)
            path = Path(inst)
            if owner is None or not (path / 'IDENTITY.md').is_file():
                return {'ok': False, 'error': 'the requester is not a registered instance under this global directory'}
            try:
                cwd = Path((path / 'local' / 'workdir').read_text().strip())
            except OSError:
                cwd = path.parent
            if not cwd.is_absolute() or not cwd.is_dir():
                cwd = path.parent
            ident = uuid.uuid4().hex
            logs = path / 'jobs'
            logs.mkdir(exist_ok=True)
            job = {'id': ident, 'instance': inst, 'owner': owner, 'command': cmd, 'description': desc[:1000],
                   'state': 'queued', 'cwd': str(cwd), 'log': str(logs / (ident + '.log')), 'created_at': time.time()}
            self.save(job)
            self.jobs[ident] = job
            self.cv.notify()
            return {'ok': True, 'job': public(job)}

    def loop(self):
        while True:
            with self.cv:
                if not self.running:
                    return
                job = next((j for j in self.jobs.values() if j['state'] == 'queued'), None)
                if job is None:
                    self.cv.wait()
                    continue
                self.current_id = job['id']
                try:
                    job.update(state='running', started_at=time.time())
                    self.save(job)
                    env = dict(os.environ, AAIO_HOME=str(self.home), AAIO_INST=job['instance'])
                    # A background job belongs to the instance, not to the model session / namespace that submitted it.
                    env.pop('AAIO_SESSION', None)
                    env.pop('AAIO_IN_NAMESPACE', None)
                    with open(job['log'], 'ab') as log:
                        proc = self.proc = subprocess.Popen(
                            [sys.executable, str(Path(__file__).resolve()), '--guard', str(os.getpid()), job['command']],
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                            cwd=job['cwd'], env=env, start_new_session=True,
                        )
                except (OSError, ValueError) as e:
                    self.finish(job, 'failed', error=str(e))
                    self.current_id = self.proc = None
                    continue
            code = proc.wait()
            with self.cv:
                state = 'cancelled' if job['state'] == 'stopping' else ('done' if code == 0 else 'failed')
                self.finish(job, state, code)
                self.current_id = self.proc = None


def reap_descendants():
    """subreaper adopts grandchildren left behind by the job's shell (including ones in their own session)."""
    pid = os.getpid()
    children = Path(f'/proc/{pid}/task/{pid}/children')
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            adopted = children.read_text().split()
        except OSError:
            return
        if not adopted:
            return
        for child in adopted:
            try:
                os.kill(int(child), signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            while os.waitpid(-1, os.WNOHANG)[0] != 0:
                pass
        except ChildProcessError:
            return
        time.sleep(.025)


def guard(parent: int, command: str) -> int:
    """A separate process guards one shell process group: cleans up on the stop button or when serve disappears; takes no stdin from the user's session."""
    stopped = False

    def stop(_sig, _frame):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if os.getppid() != parent or stopped:
        return 130
    # Linux PR_SET_CHILD_SUBREAPER; other systems lack it and record descendants by ppid periodically instead
    subreaper = not NO_PROC and ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
    proc = subprocess.Popen(['/bin/bash', '-c', command], stdin=subprocess.DEVNULL, start_new_session=True)
    seen, next_scan = {}, 0.0

    def send(sig):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass

    while proc.poll() is None and not stopped and os.getppid() == parent:
        if NO_PROC and time.monotonic() >= next_scan:
            seen.update(tree_snapshot([proc.pid, *seen]))
            next_scan = time.monotonic() + 1
        time.sleep(.1)
    cancelled = stopped or os.getppid() != parent
    if cancelled and proc.poll() is None:
        send(signal.SIGTERM)
        try:
            proc.wait(timeout=.8)
        except subprocess.TimeoutExpired:
            pass
    if NO_PROC:
        seen.update(tree_snapshot([proc.pid, *seen]))
    send(signal.SIGKILL)      # the shell has exited but may still have children in its group; leave none behind
    rc = proc.wait()
    if subreaper:
        reap_descendants()
    kill_snapshot(seen)       # non-Linux: grandchildren in their own session (only non-Linux has any)
    return 130 if cancelled else (128 - rc if rc < 0 else rc)


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--guard':
        sys.exit(guard(int(sys.argv[2]), sys.argv[3]))
    sys.exit('the background executor is managed by the "Jobs" button of serve.py')
