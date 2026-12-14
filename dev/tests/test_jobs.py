"""Background executor: with real job processes, instances and Unix requests; never touches the real global dir."""
import json
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'instance'))
sys.path.insert(0, str(REPO / 'instance' / 'runtime'))
sys.path.insert(0, str(REPO / 'observer'))
from jobs import Executor
from jobs_client import request
from observer_data import Backend



def alive(pid):
    """The process still exists (zombies do not count); no /proc reading, so it works on macOS too."""
    out = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True)
    return out.returncode == 0 and bool(out.stdout.strip()) and not out.stdout.strip().startswith('Z')


class Jobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()   # macOS's temp dir sits behind a symlink
        self.home = root / 'home'
        self.home.mkdir()
        self.inst = root / 'team' / '.aaio'
        self.workdir = root / 'workspace'
        self.workdir.mkdir()
        self.other = root / 'other' / '.aaio'
        for inst in (self.inst, self.other):
            (inst / 'local').mkdir(parents=True)
            (inst / 'local/home').write_text(str(self.home))
            (inst / 'local/workdir').write_text(str(self.workdir))
            (inst / 'IDENTITY.md').touch()
        (self.home / 'registry.toml').write_text('\n'.join(
            f'[[instance]]\nname = "{name}"\npath = "{inst}"\nrole = "worker"\n'
            for name, inst in [('team', self.inst), ('other', self.other)]))
        self.jobs = Executor(self.home)
        self.addCleanup(self.jobs.stop)

    def req(self, action, **kwargs):
        return request(self.home, self.inst, action, **kwargs)

    def submit(self, command, desc='note'):
        result = self.req('submit', command=command, description=desc)
        self.assertTrue(result['ok'], result)
        return result['job']['id']

    def until(self, fn):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            v = fn()
            if v:
                return v
            time.sleep(.04)
        self.fail('the background job did not reach the target state in time')

    def receipt(self, ident):
        p = self.inst / 'inbox' / f'job-{ident}.md'
        self.until(p.is_file)
        return p.read_text()

    def cli(self, *args):
        # Same as how recruit actually deploys; does not borrow this instance's script paths.
        import shutil
        for name in ('ops.py', 'jobs_client.py', 'roster.py'):
            shutil.copy(REPO / 'instance' / 'runtime' / name, self.inst / name)
        return subprocess.run([sys.executable, self.inst / 'ops.py', 'jobs', *args],
                              text=True, capture_output=True, timeout=6)

    def test_off_refuses_and_no_queue_is_created(self):
        r = self.cli('printf no', 'not started')
        self.assertEqual(r.returncode, 1)
        self.assertIn('has not started', r.stderr)
        self.assertFalse((self.home / 'jobs').exists())

    def test_success_failure_and_receipt_fixed_budget(self):
        self.assertTrue(self.jobs.start()['ok'])
        (self.inst / 'local/budget').write_text('20')
        with mock.patch('jobs.poke') as poke:
            r = self.cli('pwd; printf "log"', 'full run')
            self.assertEqual(r.returncode, 0, r.stderr)
            ident = r.stdout.strip().split(': ')[-1]
            done = self.receipt(ident)
            self.assertIn('budget: 1\n', done)
            self.assertIn('full run', done)
            self.assertIn(str(self.workdir), (self.inst / 'jobs' / f'{ident}.log').read_text())
            failed = self.submit('exit 19')
            self.assertIn('Exit code: 19', self.receipt(failed))
            self.assertIn('budget: 1\n', self.receipt(failed))
            self.until(lambda: poke.call_count == 2)
        self.assertEqual((self.inst / 'local/budget').read_text(), '20')
        self.assertFalse((self.inst / 'local/budget.db').exists())
        self.assertFalse(request(self.home, self.other, 'status', id=ident)['ok'])
        listed = self.cli('list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn('No running background jobs', listed.stdout)
        self.assertIn('2 finished', listed.stdout)
        self.assertEqual(len(json.loads(self.cli('list', '--all', '--json').stdout)), 2)

    def test_list_defaults_to_active_and_supports_all_limit_json(self):
        self.jobs.directory.mkdir()
        for i in range(15):
            ident = f'hist{i:02d}'
            self.jobs.save({'id': ident, 'instance': str(self.inst), 'owner': 'team', 'state': 'done',
                            'created_at': 1000 + i, 'ended_at': 1010 + i, 'exit_code': 0, 'notified': True,
                            'description': f'past job {i}', 'log': f'/tmp/{ident}.log', 'command': 'true'})
        self.jobs.start()
        running = self.submit('sleep 60', 'running job')
        self.until(lambda: self.req('status', id=running)['job']['state'] == 'running')

        # The server by default returns only active ones + the finished total
        resp = self.req('list')
        self.assertTrue(resp['ok'])
        self.assertEqual([j['id'] for j in resp['jobs']], [running])
        self.assertEqual(resp['finished'], 15)

        # The CLI by default lists only active ones (one line each) + one hint line
        plain = self.cli('list')
        self.assertEqual(plain.returncode, 0, plain.stderr)
        lines = plain.stdout.strip().splitlines()
        self.assertEqual(len(lines), 2, plain.stdout)
        self.assertIn(running, lines[0])
        self.assertIn('running', lines[0])
        self.assertIn('running job', lines[0])
        self.assertIn('15 more finished', lines[1])

        # --json likewise only active ones by default
        only_active = json.loads(self.cli('list', '--json').stdout)
        self.assertEqual([j['id'] for j in only_active], [running])

        # --all adds the latest 10 finished by default (by created_at, newest first) + a cut hint
        with_all = self.cli('list', '--all')
        self.assertEqual(with_all.returncode, 0, with_all.stderr)
        all_lines = with_all.stdout.strip().splitlines()
        self.assertEqual(len(all_lines), 1 + 10 + 1, with_all.stdout)
        self.assertIn('hist14', all_lines[1])
        self.assertIn('15 finished, only the latest 10 listed', all_lines[-1])

        # -n 3 implies --all, giving 1 active + the latest 3 finished
        top3 = json.loads(self.cli('list', '-n', '3', '--json').stdout)
        self.assertEqual([j['id'] for j in top3], [running, 'hist14', 'hist13', 'hist12'])

        # -n 20 lists everything, so no cut hint
        all_15 = self.cli('list', '--all', '-n', '20')
        self.assertEqual(len(all_15.stdout.strip().splitlines()), 16, all_15.stdout)
        self.assertNotIn('only the latest', all_15.stdout)

    def test_list_compat_with_legacy_server(self):
        """With an old serve/jobs.py that knows no all/limit and returns no finished, the ops.py client still lists only active ones by default."""
        import ops
        fake_jobs = [{'id': 'run1', 'state': 'running', 'created_at': 200, 'started_at': 200, 'description': 'running one'}] + [
            {'id': f'old{i}', 'state': 'done', 'created_at': 100 + i, 'ended_at': 105 + i, 'description': f'old {i}'}
            for i in range(12)
        ]
        with mock.patch('jobs_client.request', return_value={'ok': True, 'jobs': fake_jobs}):
            from io import StringIO
            buf = StringIO()
            with mock.patch('sys.stdout', buf):
                rc = ops.do_jobs(self.inst, ['list'])
            self.assertEqual(rc, 0)
            out = buf.getvalue().strip().splitlines()
            self.assertEqual(len(out), 2)
            self.assertIn('run1', out[0])
            self.assertIn('12 more finished', out[1])

            buf2 = StringIO()
            with mock.patch('sys.stdout', buf2):
                rc2 = ops.do_jobs(self.inst, ['list', '-n', '3', '--json'])
            self.assertEqual(rc2, 0)
            self.assertEqual([j['id'] for j in json.loads(buf2.getvalue())], ['run1', 'old0', 'old1', 'old2'])

    def test_cancel_self_and_shutdown_do_not_wake(self):
        self.jobs.start()
        with mock.patch('jobs.poke') as poke:
            ident = self.submit('sleep 60', 'running description')
            queued = self.submit('printf never', 'queued description')
            self.until(lambda: self.req('status', id=ident)['job']['state'] == 'running')
            badge = Backend(self.home, self.jobs).tree()['instances'][0]['jobs']
            self.assertEqual([j['description'] for j in badge], ['running description', 'queued description'])
            self.assertIn('Interrupted', self.cli('stop', queued).stdout)
            self.assertIn('budget: 0\n', self.receipt(queued))
            self.assertTrue(self.jobs.stop()['ok'])
            self.assertIn('budget: 0\n', self.receipt(ident))
            self.assertFalse(poke.called)
        self.assertFalse(self.req('list')['ok'])
        self.assertTrue(self.jobs.start()['ok'])
        self.assertEqual(self.req('status', id=ident)['job']['state'], 'cancelled')
        self.assertEqual(Backend(self.home, self.jobs).tree()['instances'][0]['jobs'], [])

    def test_combined_stop_calls_jobs_and_regular_ops(self):
        self.jobs.start()
        a = self.submit('sleep 60')
        b = request(self.home, self.other, 'submit', command='sleep 60', description='must not stop')['job']['id']
        self.cli('list')  # prepare the ops.py deployed with instances
        backend = Backend(self.home, self.jobs)
        self.assertTrue(backend.stop_instance('team')['ok'])
        self.assertIn(self.req('status', id=a)['job']['state'], ('queued', 'running'))
        result = backend.stop_instance('team', with_jobs=True)
        self.assertTrue(result['ok'], result)
        self.assertIn('budget: 0\n', self.receipt(a))
        self.assertIn(request(self.home, self.other, 'status', id=b)['job']['state'], ('queued', 'running'))

    def test_cancellation_cleans_own_detached_descendants(self):
        self.jobs.start()
        marker = self.workdir / 'guard-child.pid'
        command = (f"{sys.executable} -c 'import os, time; os.setsid(); open(\"guard-child.pid\", \"w\").write(str(os.getpid())); "
                   f"time.sleep(60)' & wait")   # not util-linux's setsid command (macOS lacks it)
        ident = self.submit(command)
        self.until(lambda: marker.exists() and marker.stat().st_size)
        pid = int(marker.read_text())
        self.assertTrue(self.req('stop', id=ident)['ok'])
        self.assertIn('budget: 0\n', self.receipt(ident))
        self.until(lambda: not alive(pid))

    def test_abrupt_serve_exit_stops_commands_and_restart_only_reports(self):
        server = subprocess.Popen([sys.executable, '-u', REPO / 'observer/ui/serve.py',
                                   '--home', self.home, '--port', '0'],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            url = re.search(r'http://127\.0\.0\.1:\d+', server.stdout.readline()).group()
            action = urllib.request.Request(url + '/api/jobs/start', data=b'{}',
                                            headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(action, timeout=4) as response:
                self.assertTrue(json.load(response)['ok'])
            marker = self.workdir / 'child.pid'
            ident = self.submit('echo $$ > child.pid; exec sleep 60')
            self.until(lambda: marker.is_file() and marker.stat().st_size)
            pid = int(marker.read_text())
            server.kill()
            server.wait(timeout=4)
            self.until(lambda: not alive(pid))
            self.assertFalse(self.req('list')['ok'])
            self.jobs.start()   # after starting, write a silent receipt for it, no rerun
            self.assertIn('budget: 0\n', self.receipt(ident))
            self.assertEqual(self.req('status', id=ident)['job']['state'], 'interrupted')
        finally:
            if server.poll() is None:
                server.terminate()
            server.wait(timeout=5)
            server.stdout.close()

    def test_recovers_job_as_interrupted_not_run_again(self):
        self.jobs.directory.mkdir()
        ident = 'example'
        original = {'id': ident, 'instance': str(self.inst), 'owner': 'team', 'state': 'running',
                    'created_at': 1, 'description': 'interrupted last time', 'log': 'oldlog', 'command': 'touch should-not-exist'}
        self.jobs.save(original)
        self.jobs.start()
        self.assertIn('budget: 0\n', self.receipt(ident))
        self.assertEqual(self.req('status', id=ident)['job']['state'], 'interrupted')
        self.assertFalse((self.workdir / 'should-not-exist').exists())


if __name__ == '__main__':
    unittest.main()
