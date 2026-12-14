"""Codex quota: real rollout shapes, exact thread matching, shell wrappers and the end-of-turn hook."""
from datetime import datetime, timezone
import importlib.util
import json
import shlex
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('codex_quota_turn_test', REPO / 'adapters' / 'codex' / 'run.py')
CODEX = importlib.util.module_from_spec(spec)
spec.loader.exec_module(CODEX)
QUOTA = CODEX.codex_quota


def window(duration, used, resets=1700010000):
    return {'window_minutes': duration, 'used_percent': used, 'resets_at': resets}


def token(at, primary=None, secondary=None, limit='codex'):
    return {'timestamp': datetime.fromtimestamp(at, timezone.utc).isoformat().replace('+00:00', 'Z'),
            'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': {
                'limit_id': limit, 'primary': primary, 'secondary': secondary}}}


class CodexQuota(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()   # macOS's temp dir sits behind a symlink
        self.inst = self.root / 'work' / '.aaio'
        (self.inst / 'local').mkdir(parents=True)
        self.home = self.root / 'wrapper-home'
        self.rollout = self.home / 'sessions/2026/11/18/rollout-2026-11-18T20-01-30-exact-thread.jsonl'
        self.rollout.parent.mkdir(parents=True)
        self.out = self.inst / QUOTA.QUOTA_NAME

    def lines(self, events):
        self.rollout.write_text(''.join(json.dumps(e) + '\n' for e in events), encoding='utf-8')

    def test_same_turn_picks_latest_windows_by_duration_not_slot(self):
        self.lines([
            token(100, window(300, 70), window(10080, 199)),  # an old turn does not count
            token(200, window(10080, 21), window(300, 25)),
            token(201, window(300, 0, 500), None),
            token(202, window(300, 90), window(10080, 90), limit='other-quota'),
            token(203, window(300, None), window(60, 90)),
        ])
        self.assertEqual(QUOTA.snapshot(self.rollout, 198), {
            'source': 'codex', 'ts': 201.0, 'windows': [
                {'name': 'five_hour', 'utilization': 0.0, 'resets_at': 500},
                {'name': 'seven_day', 'utilization': .21, 'resets_at': 1700010000},
            ]})

    def test_missing_or_not_new_preserves_old_file(self):
        self.lines([token(100, window(300, 90)), token(200, window(300, 'unknown'))])
        self.out.write_text('old')
        QUOTA.refresh(self.inst, self.home, 'exact-thread', 150)
        self.assertEqual(self.out.read_text(), 'old')
        QUOTA.refresh(self.inst, self.home, 'somebody-else', 0)
        self.assertEqual(self.out.read_text(), 'old')

    def test_relative_index_and_fallback_never_cross_thread(self):
        indexed = self.home / 'custom.jsonl'
        indexed.touch()
        db = self.home / 'state_5.sqlite'
        conn = sqlite3.connect(db)
        with conn:
            conn.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
            conn.execute('INSERT INTO threads VALUES (?,?)', ('exact-thread', indexed.name))
        conn.close()
        self.lines([token(100, window(300, 12))])
        self.assertEqual(QUOTA.rollout_file(self.home, 'exact-thread'), indexed)
        self.assertIsNone(QUOTA.rollout_file(self.home, '*'))
        indexed.unlink()
        self.assertEqual(QUOTA.rollout_file(self.home, 'exact-thread'), self.rollout)
        self.assertIsNone(QUOTA.rollout_file(self.home, 'thread'), 'never match by the suffix of another thread')

    def test_tail_boundary_and_invalid_records(self):
        data = json.dumps(token(200, window(10080, 18)))
        self.rollout.write_bytes((('x' * 4096) + '\n' + data + '\n{"partial":').encode())
        with mock.patch.object(QUOTA, 'TAIL_BYTES', len(data.encode()) + 25):
            out = QUOTA.snapshot(self.rollout, 105)
        self.assertEqual(out['windows'][0]['name'], 'seven_day')
        self.assertEqual(out['windows'][0]['utilization'], .18)

    def test_turn_end_uses_quota_home_without_changing_process_env(self):
        fake = self.root / 'cli.py'
        record = token(200, window(300, 36), window(10080, 54))
        fake.write_text(f'''
import datetime, json, os
from pathlib import Path
assert os.environ['CODEX_HOME'] == {str(self.root / 'exec-home')!r}
e = {record!r}
e['timestamp'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
Path({str(self.rollout)!r}).write_text(json.dumps(e) + '\\n')
print(json.dumps({{'type': 'thread.started', 'thread_id': 'exact-thread'}}))
print(json.dumps({{'type': 'turn.completed', 'usage': {{}}}}))
''', encoding='utf-8')
        cfg = {'quota_home': str(self.home), 'codex_home': str(self.root / 'exec-home'),
               'command': shlex.join([sys.executable, str(fake)])}
        with mock.patch.dict(CODEX.os.environ, {'AAIO_TEST_CODEX_CMD': ''}):
            code, translator, _ = CODEX.turn(self.inst, cfg, 'sid', '', 'test')
        self.assertEqual(code, 0)
        self.assertTrue(translator.completed)
        data = json.loads(self.out.read_text())
        self.assertLessEqual(data['ts'], time.time())
        self.assertEqual([w['utilization'] for w in data['windows']], [.36, .54])

    def test_default_quota_home_uses_effective_codex_home(self):
        with mock.patch.dict(CODEX.os.environ, {'CODEX_HOME': str(self.root / 'inherited')}):
            self.assertEqual(CODEX.quota_home({}, CODEX.adapter_env({})), self.root / 'inherited')
            cfg = {'codex_home': str(self.root / 'selected')}
            self.assertEqual(CODEX.quota_home(cfg, CODEX.adapter_env(cfg)), self.root / 'selected')
        self.assertEqual(CODEX.quota_home({}, {}), Path.home() / '.codex')


if __name__ == '__main__':
    unittest.main()


def used(at, prompt):
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat().replace('+00:00', 'Z')
    return {'timestamp': stamp, 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
        'total_token_usage': {'input_tokens': prompt * 9}, 'model_context_window': 475000,
        'last_token_usage': {'input_tokens': prompt, 'cached_input_tokens': prompt - 5}}}}


class RequestInputsTest(unittest.TestCase):
    """follow each request's input tokens in the rollout and attach them as `prompt_tokens`."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.rollout = self.home / 'sessions/2026/11/25/rollout-2026-11-25T17-26-38-th-1.jsonl'
        self.rollout.parent.mkdir(parents=True)
        self.rollout.write_text('', encoding='utf-8')

    def add(self, *events, raw=b''):
        with self.rollout.open('ab') as f:
            for e in events:
                f.write(json.dumps(e).encode() + b'\n')
            f.write(raw)

    def test_new_readings_once_each_and_only_this_call(self):
        self.add(used(100, 50000))                                  # from the previous call: does not count
        probe = QUOTA.RequestInputs(self.home, 150, lambda: 'th-1')
        self.assertIsNone(probe.take())
        self.add(used(200, 61000), used(201, 62000))
        self.assertEqual(probe.take(), 62000)                       # two arrive together: give the newest
        self.assertIsNone(probe.take())                             # the same number only once
        half = json.dumps(used(202, 63000)).encode()
        self.add(raw=half[:20])                                     # half written
        self.assertIsNone(probe.take())
        self.add(raw=half[20:] + b'\n')
        self.assertEqual(probe.take(), 63000)

    def test_no_thread_or_file_is_just_nothing(self):
        self.assertIsNone(QUOTA.RequestInputs(self.home, 0, lambda: '').take(wait=0.2))
        start = time.monotonic()
        self.assertIsNone(QUOTA.RequestInputs(self.home, 0, lambda: 'other').take(wait=5))
        self.assertLess(time.monotonic() - start, 1, 'no idle waiting when the file is missing')

    def test_resume_normalizes_only_verified_thread_totals(self):
        old, new = used(100, 301), used(200, 301)
        for event, n in [(old, 2), (new, 3)]:
            event["payload"]["info"]["total_token_usage"] = {"input_tokens": 301*n, "output_tokens": 5*n}
        self.add(old, new)
        probe = QUOTA.RequestInputs(self.home, 150, lambda: 'th-1')
        out = []
        with mock.patch.object(CODEX, 'emit_event', lambda t, p: out.append(p)):
            tr = CODEX.Translator('m', 'cx', probe=probe.take, turn_totals=probe.turn_totals)
            tr.feed({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}})
            tr.feed({'type': 'turn.completed', 'usage': {'input_tokens': 903, 'output_tokens': 15}})
        self.assertEqual(out[0]['usage'], {'completion_tokens': 5, 'total_tokens': 306, 'prompt_tokens': 301})
        self.assertEqual(probe.turn_totals(701, 11), (701, 11))  # older CLI reports turn usage
        self.assertEqual(probe.turn_totals(301, 5), (301, 5))
        probe.before = (1000, 20)  # counters reset
        self.assertEqual(probe.turn_totals(903, 15), (903, 15))

    def test_translator_puts_readings_on_replies(self):
        probe = QUOTA.RequestInputs(self.home, 150, lambda: 'th-1')
        out = []
        with mock.patch.object(CODEX, 'emit_event', lambda t, p: out.append((t, p))):
            tr = CODEX.Translator('m', 'cx', probe=lambda wait: probe.take(wait))
            tr.feed({'type': 'thread.started', 'thread_id': 'th-1'})
            tr.feed({'type': 'item.started', 'item': {'id': 'item_0', 'type': 'command_execution', 'command': 'ls'}})
            self.add(used(200, 1000))
            tr.feed({'type': 'item.completed', 'item': {'id': 'item_0', 'type': 'command_execution',
                                                        'command': 'ls', 'aggregated_output': 'a', 'exit_code': 0}})
            tr.feed({'type': 'item.completed', 'item': {'id': 'item_1', 'type': 'agent_message', 'text': 'done'}})
            self.add(used(201, 1200))
            tr.feed({'type': 'turn.completed', 'usage': {'input_tokens': 2200, 'output_tokens': 30}})
        replies = [p for t, p in out if t == 'assistant_message']
        self.assertNotIn('usage', replies[0])                       # no reading yet at that point
        self.assertEqual(replies[-1]['usage'], {'completion_tokens': 30, 'total_tokens': 2230,
                                                'prompt_tokens': 1200})
