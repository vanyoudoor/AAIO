"""The balance is independent of model turns; compatible with old books, deduplicated with message retries, no lost concurrent updates."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'instance' / 'runtime'))
import budget_ledger as ledger


class Budget(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.inst = Path(tmp.name)
        (self.inst / 'runtime').mkdir()
        (self.inst / 'runtime/budget_ledger.py').touch()
        (self.inst / 'local').mkdir()
        (self.inst / 'inbox').mkdir()

    def incoming(self, name, budget):
        (self.inst / 'inbox' / name).write_text(f'budget: {budget}\n\ncontent', encoding='utf-8')

    def test_max_on_receive_only_once_and_per_send_debit(self):
        self.incoming('first.md', 10)
        self.assertEqual(ledger.debit(self.inst, 'send-1'), 9)
        self.incoming('small.md', 1)
        ledger.reconcile(self.inst)
        self.assertEqual(ledger.balance(self.inst), 9)
        self.assertEqual(ledger.debit(self.inst, 'send-2'), 8)
        self.assertEqual(ledger.debit(self.inst, 'send-1'), 9, 'a retry returns the first value without debiting')
        ledger.reconcile(self.inst)
        self.assertEqual(ledger.balance(self.inst), 8, 'messages not moved away do not top it up to 10 again')
        self.incoming('larger.md', 16)
        ledger.receive_if_ready(self.inst, 'larger.md', 16)
        self.assertEqual(ledger.balance(self.inst), 16)
        self.assertEqual(ledger.debit(self.inst, 'send-3'), 15)

    def test_receipt_and_debit_share_a_transactional_balance(self):
        ledger.receive_if_ready(self.inst, 'new.md', 30)
        with ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(lambda i: ledger.debit(self.inst, str(i)), range(24)))
        self.assertEqual(sorted(values), list(range(6, 30)))
        self.assertEqual(ledger.balance(self.inst), 6)
        ledger.receive_if_ready(self.inst, 'new.md', 30)
        self.assertEqual(ledger.balance(self.inst), 6)

    def test_legacy_migrates_remaining_balance_and_does_not_recredit_last_wake(self):
        loc = self.inst / 'local'
        (loc / 'budget').write_text('10\n')
        (loc / 'budget-sent').write_text('2\n')
        (loc / 'session').write_text('old\n')
        self.incoming('old.md', 10)
        self.incoming('new.md', 1)
        conn = sqlite3.connect(loc / 'events.db')
        with conn:
            conn.execute('CREATE TABLE events(session_id,type,seq,payload)')
            encoded = gzip.compress(json.dumps({'files': ['old.md']}).encode())
            conn.execute('INSERT INTO events VALUES (?,?,?,?)', ('old', 'user_message', 1, encoded))
        conn.close()
        ledger.reconcile(self.inst)
        self.assertEqual(ledger.balance(self.inst), 8)

    def test_zero_floor_and_budgetless_file_default(self):
        self.assertEqual(ledger.debit(self.inst, 'zero'), 0)
        (self.inst / 'inbox' / 'job-test.md').write_text('from: @jobs\nbudget: 1\n\ndone')
        ledger.reconcile(self.inst)
        self.assertEqual(ledger.balance(self.inst), 1)
        self.assertEqual(ledger.debit(self.inst, 'next'), 0)
        ledger.reconcile(self.inst)
        self.assertEqual(ledger.balance(self.inst), 0)
        (self.inst / 'inbox' / 'bare.md').write_text('bare message\nbudget: 999\n')
        ledger.reconcile(self.inst)
        self.assertEqual(ledger.balance(self.inst), 1)


if __name__ == '__main__':
    unittest.main()
