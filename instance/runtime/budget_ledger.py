"""Persistent message balance of an instance; delivery, the observer and waking share one SQLite write lock."""
from contextlib import contextmanager
import gzip
import json
import re
import sqlite3
from pathlib import Path

DB = 'local/budget.db'
FIELD = re.compile(r'^([a-zA-Z][\w-]*):(?:\s|$)')


def old_int(inst: Path, name: str) -> int:
    try:
        return max(0, int((inst / 'local' / name).read_text()))
    except (ValueError, OSError):
        return 0


def legacy_seen(inst: Path) -> list[str]:
    """The last old-style wake already counted this batch into the balance; after the upgrade it is not added again."""
    db = inst / 'local' / 'events.db'
    if not db.is_file():
        return []
    try:
        session = (inst / 'local' / 'session').read_text().strip()
        conn = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)
        try:
            for seq, payload in conn.execute("SELECT seq,payload FROM events WHERE session_id=? AND type='user_message' ORDER BY seq DESC", (session,)):
                data = json.loads(gzip.decompress(payload))
                if data.get('_blob_ref'):
                    ref = conn.execute('SELECT blob FROM event_blobs WHERE session_id=? AND seq=?', (session, seq)).fetchone()
                    data = json.loads(gzip.decompress(ref[0])) if ref else {}
                if isinstance(data.get('files'), list):
                    return [f for f in data['files'] if isinstance(f, str) and f != 'ERROR.md']
        finally:
            conn.close()
    except (OSError, ValueError, sqlite3.Error):
        return []
    return []


@contextmanager
def ledger(inst: Path):
    (inst / 'local').mkdir(exist_ok=True)
    conn = sqlite3.connect(inst / DB, timeout=15)
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('CREATE TABLE IF NOT EXISTS balance (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS received (id TEXT PRIMARY KEY)')
        conn.execute('CREATE TABLE IF NOT EXISTS spent (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
        row = conn.execute('SELECT value FROM balance WHERE id=1').fetchone()
        if row is None:
            value = max(0, old_int(inst, 'budget') - old_int(inst, 'budget-sent'))
            conn.execute('INSERT INTO balance VALUES (1,?)', (str(value),))
            conn.executemany('INSERT OR IGNORE INTO received VALUES (?)', ((f,) for f in legacy_seen(inst.resolve())))
        yield conn
        conn.commit()
    finally:
        conn.close()


def apply_receipts(conn, receipts):
    value = int(conn.execute('SELECT value FROM balance WHERE id=1').fetchone()[0])
    new = value
    for uid, incoming in receipts:
        if conn.execute('INSERT OR IGNORE INTO received VALUES (?)', (uid,)).rowcount:
            new = max(new, incoming)
    if new != value:
        conn.execute('UPDATE balance SET value=? WHERE id=1', (str(new),))
    return new


def inbox_receipts(inst: Path) -> list[tuple[str, int]]:
    try:
        paths = list((inst / 'inbox').iterdir())
    except FileNotFoundError:
        return []
    out = []
    for path in paths:
        if path.name.startswith('.') or path.name.endswith('.tmp') or not path.is_file():
            continue
        uid, value = path.name, None
        try:
            with path.open(encoding='utf-8', errors='replace') as f:
                for line in f:
                    m = FIELD.match(line)
                    if not m:
                        break
                    field = m[1]
                    text = line[m.end():].strip()
                    if field == 'budget' and value is None and text.isdecimal():
                        value = int(text)
                    elif path.name == 'ERROR.md' and field == 'receipt-id':
                        uid = 'ERROR.md:' + text
        except (OSError, ValueError):
            continue
        out.append((uid, 1 if value is None else value))
    return out


def reconcile(inst: Path):
    """Catch deliveries dropped on disk by hand, job receipts, and deliveries that crashed after publishing but before being booked."""
    receipts = inbox_receipts(inst)
    if receipts:
        with ledger(inst) as conn:
            apply_receipts(conn, receipts)


def receive_if_ready(inst: Path, filename: str, budget: int):
    # During a rolling upgrade old instances still write the old per-turn pointer; do not build the new ledger for them before they upgrade.
    if (inst / 'runtime' / 'budget_ledger.py').is_file():
        with ledger(inst) as conn:
            apply_receipts(conn, [(filename, budget)])


def debit(inst: Path, send_id: str) -> int:
    """Delivery retries of the same original are not charged again; the balance computed last time is reused."""
    with ledger(inst) as conn:
        prior = conn.execute('SELECT value FROM spent WHERE id=?', (send_id,)).fetchone()
        if prior:
            return int(prior[0])
        value = max(0, apply_receipts(conn, inbox_receipts(inst)) - 1)
        conn.execute('UPDATE balance SET value=? WHERE id=1', (str(value),))
        conn.execute('INSERT INTO spent VALUES (?,?)', (send_id, str(value)))
        return value


def balance(inst: Path) -> int:
    with ledger(inst) as conn:
        return int(conn.execute('SELECT value FROM balance WHERE id=1').fetchone()[0])
