"""Read quota from the current Codex thread's local records; no model call, no network, no credentials read."""
from datetime import datetime
import json
import math
from pathlib import Path
import re
import sqlite3
import time

QUOTA_NAME = 'local/quota.json'
WINDOWS = {300: 'five_hour', 10080: 'seven_day'}
STATE_DB = re.compile(r'state_(\d+)\.sqlite\Z')
THREAD = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
ROLLOUT_NAME = re.compile(r'rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)\.jsonl\Z')
TAIL_BYTES = 8 * 1024 * 1024


def rollout_file(home: Path, thread: str) -> Path | None:
    """Old and new Codex both match the thread exactly; Codex's SQLite index is preferred."""
    if not THREAD.fullmatch(thread):
        return None
    home = home.resolve()
    dbs = [(int(m[1]), p) for p in home.glob('state_*.sqlite') if (m := STATE_DB.fullmatch(p.name))]
    for _, db in sorted(dbs, reverse=True):
        try:
            conn = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=.15)
            try:
                row = conn.execute('SELECT rollout_path FROM threads WHERE id=?', (thread,)).fetchone()
            finally:
                conn.close()
            if row and isinstance(row[0], str) and row[0]:
                path = (home / row[0]).resolve()
                if path.is_relative_to(home) and path.suffix == '.jsonl' and path.is_file():
                    return path
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            continue
    # Fall back to the date dirs only when an old CLI built no index; never borrow another thread or another CODEX_HOME.
    pattern = f'rollout-*-{thread}.jsonl'
    for folder in ('sessions/*/*/*', 'archived_sessions'):
        for candidate in home.glob(f'{folder}/{pattern}'):
            match = ROLLOUT_NAME.fullmatch(candidate.name)
            if not match or match[1] != thread:
                continue
            path = candidate.resolve()
            if path.is_relative_to(home) and path.is_file():
                return path
    return None


def finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except (OverflowError, ValueError):
        return None
    return value if math.isfinite(value) else None


def stamp(value) -> float | None:
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            return dt.timestamp() if dt.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            return None
    return finite(value)


def snapshot(path: Path, started_at: float) -> dict | None:
    """Scan a bounded tail for quota written this turn; the result keeps its original sample time, so old data is never refreshed with the current time."""
    with path.open('rb') as f:
        size = f.seek(0, 2)
        begin = max(0, size - TAIL_BYTES)
        if begin:
            f.seek(begin - 1)
            # If the byte before is not a newline, drop the broken first line of the tail (do not read an arbitrarily long whole line).
            boundary = f.read(1) == b'\n'
        else:
            f.seek(0)
            boundary = True
        raw = f.read(TAIL_BYTES)
    lines = raw.splitlines()
    latest = {}
    for line in reversed(lines if boundary else lines[1:]):
        if b'"rate_limits"' not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict) or event.get('type') != 'event_msg':
            continue
        payload = event.get('payload')
        if not isinstance(payload, dict) or payload.get('type') != 'token_count':
            continue
        ts = stamp(event.get('timestamp'))
        if ts is None or ts < started_at:
            continue
        info = payload.get('rate_limits')
        if not isinstance(info, dict) or info.get('limit_id') not in (None, '', 'codex'):
            continue                            # do not take another model's/bucket's window as the main Codex quota
        for key in ('primary', 'secondary'):
            row = info.get(key)
            if not isinstance(row, dict):
                continue
            duration = finite(row.get('window_minutes'))
            used = finite(row.get('used_percent'))
            if duration not in WINDOWS or used is None or used < 0:
                continue
            name = WINDOWS[duration]
            if name in latest and latest[name][0] >= ts:
                continue
            reset = finite(row.get('resets_at'))
            latest[name] = (ts, {'name': name, 'utilization': min(used, 100) / 100,
                                 'resets_at': int(reset) if reset is not None and reset > 0 else None})
    if not latest:
        return None
    return {'source': 'codex', 'ts': max(ts for ts, _ in latest.values()),
            'windows': [latest[name][1] for name in WINDOWS.values() if name in latest]}


def refresh(inst: Path, home: Path, thread: str, started_at: float) -> None:
    """Quota is for display only; missing or bad records, or a failed lookup/write, never affect the model's turn and leave the old snapshot alone."""
    dest = inst / QUOTA_NAME
    tmp = dest.with_name('.' + dest.name + '.tmp')
    try:
        if not thread:
            return
        rollout = rollout_file(home, thread)
        if rollout is None or (record := snapshot(rollout, started_at)) is None:
            return
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        tmp.replace(dest)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return


class RequestInputs:
    """While a turn runs, follow the per-**request** input tokens in the same rollout.

    `codex exec --json` reports aggregate usage in `turn.completed`, which is not the context size; at the end of
    each request codex writes an `event_msg/token_count` to the rollout, whose `info.last_token_usage.input_tokens` (cache
    included) is the input actually sent in that request: the contract's `prompt_tokens`. Only newly written lines are read
    (remembering the position), and only those after this call started; `take()` hands out the latest reading **not yet
    handed out**, or None if there is nothing new. Unreadable, broken lines or a missing file just mean "nothing" and do
    not affect the turn.
    """

    def __init__(self, home: Path, started_at: float, thread=lambda: ''):
        self.home = home
        self.started_at = started_at
        self.thread = thread
        self.path: Path | None = None
        self.offset = 0
        self.rest = b''
        self.before: tuple[int, int] | None = None
        self.current: tuple[int, int] | None = None
        self.fresh: int | None = None
        self.next_try = 0.0                         # when the file is missing, do not search the dirs on every reply

    def _locate(self) -> bool:
        if self.path is not None:
            return True
        thread = self.thread() or ''
        if not thread or time.monotonic() < self.next_try:
            return False
        self.next_try = time.monotonic() + 2.0
        try:
            path = rollout_file(self.home, thread)
            if path is None:
                return False
            size = path.stat().st_size
        except (OSError, ValueError, RuntimeError):
            return False
        self.path = path
        self.offset = max(0, size - TAIL_BYTES)      # a resumed old thread's record may be long: read only the tail (then filter by time)
        self.rest = b'' if self.offset == 0 else None   # None = the first line may be broken; drop it
        return True

    def poll(self) -> None:
        if not self._locate():
            return
        try:
            with self.path.open('rb') as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return
        if not data:
            return
        self.offset += len(data)
        broken = self.rest is None
        data = (self.rest or b'') + data
        lines = data.split(b'\n')
        self.rest = lines.pop()                     # the last piece has no newline: half written, read it next time
        if broken:
            if not lines:                           # the broken line is not finished yet: drop the whole piece, still broken
                self.rest = None
                return
            lines = lines[1:]
        for line in lines:
            if b'"token_count"' not in line:
                continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or event.get('type') != 'event_msg':
                continue
            payload = event.get('payload')
            if not isinstance(payload, dict) or payload.get('type') != 'token_count':
                continue
            ts = stamp(event.get('timestamp'))
            info = payload.get('info')
            if ts is None or not isinstance(info, dict):
                continue
            total = info.get('total_token_usage')
            if isinstance(total, dict):
                pair = total.get('input_tokens'), total.get('output_tokens')
                if all(type(n) is int and n >= 0 for n in pair):
                    if ts < self.started_at:
                        self.before = pair
                    else:
                        self.current = pair
            if ts < self.started_at:
                continue
            last = info.get('last_token_usage')
            value = last.get('input_tokens') if isinstance(last, dict) else None
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                self.fresh = value

    def turn_totals(self, inputs: int, outputs: int) -> tuple[int, int]:
        """Subtract earlier turns only for verified thread-wide counters (Codex 0.177.4)."""
        if self.before and self.current == (inputs, outputs):
            old_in, old_out = self.before
            if inputs >= old_in and outputs >= old_out:
                return inputs - old_in, outputs - old_out
        return inputs, outputs

    def take(self, wait: float = 0.0) -> int | None:
        """The latest reading not yet handed out; if none, wait up to `wait` seconds (used at turn end: the rollout may hit disk a bit later)."""
        deadline = time.monotonic() + wait
        if wait:
            self.next_try = 0.0                     # turn end: look for the file once more, ignoring the throttle
        while True:
            self.poll()
            if self.fresh is not None or self.path is None or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        value, self.fresh = self.fresh, None
        return value
