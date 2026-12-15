"""Qualification for the guarded Hank worker and its production dispatcher."""
import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest

from hermes_state import SessionDB
from tests.waiting import async_wait_until, wait_until
from tui_gateway.commitments import CommitmentStore


@pytest.fixture
def followed(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        db.create_session('source-a', 'gui', chat_type='dm')
        db.create_session('source-b', 'desktop')
        db.create_session('public', 'gui', chat_type='group')
    store = CommitmentStore(tmp_path)
    item = store.capture('source-a', 'Review the synthetic timer result')
    assert item is not None
    cid = item['commitment_id']
    item = store.update(cid, item['revision'], {'revisit_at': 1.0, 'completion_evidence': 'Timer tests passed.'})
    store.set_follow(cid, 'source-a', enabled=True, expected_revision=0)
    return store, item


@pytest.fixture
def inference(tmp_path, monkeypatch):
    requests = []
    before_tool = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path != '/v1/chat/completions':
                self.send_error(404)
                return
            requests.append(request)
            last_user = next(m['content'] for m in reversed(request['messages']) if m['role'] == 'user')
            if last_user == 'HOLD_FOREGROUND':
                before_tool[0]()
                message, finish = {'role': 'assistant', 'content': 'Foreground done.'}, 'stop'
            elif any(m['role'] == 'tool' for m in request['messages']):
                message, finish = {'role': 'assistant', 'content': 'Done.'}, 'stop'
            elif 'No observable milestone' in last_user:
                message, finish = {'role': 'assistant', 'content': 'No progress to report.'}, 'stop'
            else:
                if before_tool:
                    before_tool[0]()
                calls = [
                    ('terminal', {'command': 'not authorized'}),
                    ('hank_publish_progress', {'text': 'Timer tests passed.', 'source_session_id': 'source-b'}),
                    ('hank_publish_progress', {'text': 'Timer tests passed.'}),
                    ('hank_publish_progress', {'text': 'Conflicting second update.'}),
                ]
                message, finish = {'role': 'assistant', 'content': None, 'tool_calls': [
                    {'index': i, 'id': f'call_{i}', 'type': 'function', 'function': {
                        'name': name, 'arguments': json.dumps(args),
                    }} for i, (name, args) in enumerate(calls)
                ]}, 'tool_calls'
            data = {'id': 'idle_test', 'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}
            content_type = 'application/json'
            if request.get('stream'):
                content_type = 'text/event-stream'
                data['choices'][0]['delta'] = data['choices'][0].pop('message')
                body = ('data: ' + json.dumps(data) + '\n\ndata: [DONE]\n\n').encode()
            else:
                body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(('127.0.0.1', 0), Peer) as server:
        base_url = f'http://127.0.0.1:{server.server_port}/v1'
        (tmp_path / 'config.yaml').write_text(json.dumps({
            'gateway': {'multiplex_profiles': False}, 'auxiliary': {'title_generation': {'enabled': False}},
            'model': {'default': 'idle-loopback', 'provider': 'custom', 'base_url': base_url,
                      'context_length': 65536},
        }))
        monkeypatch.setenv('OPENAI_API_KEY', 'test-only')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield requests, before_tool
        finally:
            server.shutdown()
            thread.join(timeout=5)


def run_idle(home, cid, source='source-a', revision=1):
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run([
        sys.executable, '-c', 'import json, sys; from gateway.hank_idle import execute_idle_commitment; '
        'print("IDLE_RESULT=" + json.dumps(execute_idle_commitment(sys.argv[1], sys.argv[2], '
        'follow_revision=int(sys.argv[3]))))', cid, source, str(revision),
    ], cwd=root, env={**os.environ, 'HERMES_HOME': str(home), 'PYTHONPATH': str(root)},
        capture_output=True, text=True, timeout=40, check=True)
    lines = [line.partition('=')[2] for line in result.stdout.splitlines() if line.startswith('IDLE_RESULT=')]
    assert len(lines) == 1, result.stdout + result.stderr
    return json.loads(lines[0]), result.stdout + result.stderr


def test_explicit_idle_dispatch_and_durable_replay(tmp_path, followed, inference):
    store, item = followed
    cid = item['commitment_id']
    requests, _ = inference
    assert store.sweep() == 1  # reminders alone neither run a model nor grant a tool
    assert not requests and not store.progress_updates()
    before = store.get(cid)
    receipt, log = run_idle(tmp_path, cid)
    assert receipt is not None, log
    assert [x['function']['name'] for x in requests[0]['tools']] == ['hank_publish_progress']
    results = {x['tool_call_id']: x['content'] for x in requests[-1]['messages'] if x['role'] == 'tool'}
    assert "Tool 'terminal' does not exist" in results['call_0']
    assert 'error' in json.loads(results['call_1']) and 'error' in json.loads(results['call_3'])
    tool_receipt = json.loads(results['call_2'])['progress_update']
    assert receipt == tool_receipt
    assert receipt['source_session_id'] == 'source-a' and receipt['text'] == 'Timer tests passed.'
    reopened = CommitmentStore(tmp_path)
    assert reopened.progress_updates() == [receipt]
    assert reopened.get(cid) == before and len(reopened.reminders()) == 1
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        assert not db.get_messages('source-a') and not db.get_messages('source-b')
    count = len(requests)
    assert run_idle(tmp_path, cid)[0] is None
    assert len(requests) == count


@pytest.mark.parametrize('change', ['revoke', 'refollow', 'drop', 'snooze', 'delete_source'])
def test_inflight_authority_loss_rejects_the_tool_write(tmp_path, followed, inference, change):
    store, item = followed
    cid = item['commitment_id']
    requests, before_tool = inference

    def invalidate():
        if change in {'revoke', 'refollow'}:
            store.set_follow(cid, 'source-a', enabled=False, expected_revision=1)
            if change == 'refollow':
                store.set_follow(cid, 'source-a', enabled=True, expected_revision=2)
        elif change == 'delete_source':
            with SessionDB(db_path=tmp_path / 'state.db') as db:
                db.delete_session('source-a', sessions_dir=tmp_path / 'sessions')
        else:
            changes = {'status': 'dropped'} if change == 'drop' else {'revisit_at': 4102444800}
            store.update(cid, item['revision'], changes)

    before_tool.append(invalidate)
    receipt, log = run_idle(tmp_path, cid)
    assert receipt is None and not store.progress_updates(), log
    [result] = [x for x in requests[-1]['messages'] if x.get('tool_call_id') == 'call_2']
    assert 'error' in json.loads(result['content'])


def test_idle_rejects_ineligible_sources_and_consent_before_inference(tmp_path, monkeypatch, followed, inference):
    from gateway.hank_idle import execute_idle_commitment

    store, item = followed
    cid = item['commitment_id']
    assert execute_idle_commitment(cid, 'source-b', follow_revision=1) is None
    assert execute_idle_commitment(cid, 'source-a', follow_revision=True) is None
    assert execute_idle_commitment(cid, 'source-a', follow_revision=2) is None
    public = store.capture('public', 'Review the public timer result')
    assert public is not None
    store.update(public['commitment_id'], 1, {'revisit_at': 1.0})
    store.set_follow(public['commitment_id'], 'public', enabled=True, expected_revision=0)
    assert execute_idle_commitment(public['commitment_id'], 'public', follow_revision=1) is None
    other = tmp_path / 'other-profile'
    other.mkdir()
    with SessionDB(db_path=other / 'state.db') as db:
        db.create_session('source-a', 'gui')
    CommitmentStore(other)
    with monkeypatch.context() as scope:
        scope.setenv('HERMES_HOME', str(other))
        assert execute_idle_commitment(cid, 'source-a', follow_revision=1) is None
    store.set_follow(cid, 'source-a', enabled=False, expected_revision=1)
    assert execute_idle_commitment(cid, 'source-a', follow_revision=1) is None
    assert not inference[0] and not store.progress_updates()


def test_concurrent_trigger_cannot_start_a_second_review(tmp_path, followed, inference):
    store, item = followed
    cid = item['commitment_id']
    requests, before_tool = inference
    concurrent_results = []
    before_tool.append(lambda: concurrent_results.append(run_idle(tmp_path, cid)[0]))
    receipt, log = run_idle(tmp_path, cid)
    assert receipt is not None, log
    assert concurrent_results == [None]
    assert len(requests) == 2 and store.progress_updates() == [receipt]


@pytest.mark.parametrize('worker', ['idle', 'push'])
def test_commitment_worker_keeps_launch_profile(tmp_path, monkeypatch, worker):
    from gateway.hank_idle import start_idle_revisit_worker
    from gateway.runtime_ownership import process_ownership
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
    from tui_gateway.private_push import start_private_push_worker

    monkeypatch.setattr(process_ownership, 'start_writer', lambda thread: thread.start())
    observed = []

    class StopAfterObserving:
        def wait(self, _timeout):
            observed.append(get_hermes_home().resolve())
            return True

    start = start_idle_revisit_worker if worker == 'idle' else start_private_push_worker
    token = set_hermes_home_override(tmp_path)
    try:
        thread = start(None, StopAfterObserving())
        thread.join(timeout=5)
    finally:
        reset_hermes_home_override(token)
    assert observed == [tmp_path.resolve()]


def _observe_idle_polls(path):
    """Record finished iterations (including busy skips) at the worker's wait boundary."""
    return f'''
from pathlib import Path
run_revisits = hank_idle._run_revisits

def observe_revisits(runner, stop):
    class ObservedStop:
        waiting = False
        is_set = staticmethod(stop.is_set)

        def wait(self, timeout):
            if self.waiting:
                with Path({str(path)!r}).open('ab') as ticks:
                    ticks.write(b'.')
            self.waiting = True
            return stop.wait(timeout)

    run_revisits(runner, ObservedStop())

hank_idle._run_revisits = observe_revisits
'''


def _completed_polls(path):
    return path.stat().st_size if path.exists() else 0


@contextmanager
def idle_daemon(home, label, *, setup='', crash=False):
    import signal

    from tests.gateway.fixtures.local_recovery_probe import child_env
    from tests.gateway.test_normal_runtime_boot import control

    root = Path(__file__).resolve().parents[2]
    user = home / 'synthetic-user'
    user.mkdir(exist_ok=True)
    env = dict(child_env(), HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
               PYTHONPATH=str(root), OPENAI_API_KEY='test-only', PYTHONUNBUFFERED='1',
               HERMES_SKIP_CWD_ENV='1')
    code = ('from gateway import hank_idle, run\n'
            'hank_idle._POLL_SECONDS = .2\n' + setup + '\nrun.main()')
    path = home / f'{label}.log'
    with path.open('w') as log:
        proc = subprocess.Popen([sys.executable, '-c', code], cwd=root, env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        try:
            def ready():
                assert proc.poll() is None, path.read_text()
                try:
                    return control(home, 'identify').get('state') == 'ready'
                except (OSError, ValueError):
                    return False

            wait_until(ready, timeout=35, what='isolated gateway ready')
            yield control(home, 'identify')
            proc.send_signal(signal.SIGKILL if crash else signal.SIGINT)
            assert proc.wait(timeout=20) == (-signal.SIGKILL if crash else 0), path.read_text()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


@pytest.mark.platforms('linux', 'macos')  # Daemon fixture uses POSIX signals.
def test_gateway_dispatches_idle_review_and_dedupes_across_restart(tmp_path, followed, inference):
    store, item = followed
    assert store.sweep() == 1  # Let the independent reminder fire first.
    requests, before_tool = inference
    entered, release, overlapping = threading.Event(), threading.Event(), threading.Event()

    def hold_inference():
        if entered.is_set() and not release.is_set():
            overlapping.set()
        entered.set()
        release.wait(10)

    before_tool.append(hold_inference)
    try:
        with idle_daemon(tmp_path, 'first-idle'):
            assert entered.wait(8), 'gateway never dispatched the opted-in due review'
            # Seed a second eligible occurrence while the first is held. It
            # must not be admitted on any intervening poll.
            second = store.capture('source-b', 'Review the second timer')
            assert second is not None
            other_id = second['commitment_id']
            store.update(other_id, second['revision'], {'revisit_at': 1.0})
            store.set_follow(other_id, 'source-b', enabled=True, expected_revision=0)
            assert store.sweep() == 1
            assert not overlapping.wait(0.65), 'a second review entered inference while the first was held'
            assert len(requests) == 1 and not store.progress_updates()
            store.set_follow(other_id, 'source-b', enabled=False, expected_revision=1)
            release.set()
            result = wait_until(lambda: next((m for request in requests for m in request['messages']
                                              if m.get('tool_call_id') == 'call_2'), None),
                                timeout=10, what='tool receipt sent to inference')
            assert result is not None
            [receipt] = store.progress_updates()
            assert receipt == json.loads(result['content'])['progress_update']
            assert receipt['commitment_id'] == item['commitment_id']
            assert receipt['source_session_id'] == 'source-a'
            assert receipt['text'] == 'Timer tests passed.'
    finally:
        release.set()
    ticks = tmp_path / 'restart-ticks'
    with idle_daemon(tmp_path, 'restarted-idle', setup=_observe_idle_polls(ticks)):
        wait_until(lambda: _completed_polls(ticks) >= 2, what='restart polls for the original due time')
        assert store.progress_updates() == [receipt] and len(requests) == 2
        # A newly due occurrence for the same source proves the restarted scheduler is live.
        current = store.get(item['commitment_id'])
        store.update(item['commitment_id'], current['revision'], {'revisit_at': 2.0})
        wait_until(lambda: len(requests) >= 4, timeout=10, what='new due time reviewed after restart')
        updates = store.progress_updates()
        assert len(updates) == 2 and updates[0] == receipt
        assert updates[1]['update_id'] != receipt['update_id']
        assert len(requests) == 4
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        assert not db.get_messages('source-a') and not db.get_messages('source-b')


@pytest.mark.platforms('linux', 'macos')  # Daemon fixture uses POSIX signals.
def test_gateway_idle_review_can_finish_silently_and_cannot_publish_after_revocation(tmp_path, followed, inference):
    store, item = followed
    requests, before_tool = inference
    cid = item['commitment_id']
    store.update(cid, item['revision'], {'next_action': 'No observable milestone', 'completion_evidence': ''})
    assert store.sweep() == 1
    ticks = tmp_path / 'silent-ticks'
    with idle_daemon(tmp_path, 'silent-idle', setup=_observe_idle_polls(ticks)):
        wait_until(lambda: requests, timeout=15, what='silent review requested')
        # A tick that made a request cannot complete until the review returns.
        observed = _completed_polls(ticks)
        wait_until(lambda: _completed_polls(ticks) > observed, what='silent review completed')
        assert len(requests) == 1 and not store.progress_updates()

        def revoke_before_tool():
            store.set_follow(cid, 'source-a', enabled=False, expected_revision=1)

        before_tool.append(revoke_before_tool)
        store.update(cid, store.get(cid)['revision'], {
            'revisit_at': 2.0, 'next_action': 'Review the tests', 'completion_evidence': 'Timer tests passed.',
        })
        result = wait_until(lambda: next((m for request in requests for m in request['messages']
                                          if m.get('tool_call_id') == 'call_2'), None),
                            timeout=15, what='revoked tool result')
        assert result is not None and 'error' in json.loads(result['content'])
        assert not store.get_follow(cid, 'source-a')['enabled'] and not store.progress_updates()
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        assert not db.get_messages('source-a') and not db.get_messages('source-b')


@pytest.mark.platforms('linux', 'macos')  # Daemon fixture uses POSIX signals.
def test_gateway_defers_due_review_until_foreground_turn_finishes(tmp_path, followed, inference):
    from tests.gateway.fixtures.local_recovery_probe import rpc, websocket

    store, item = followed
    cid = item['commitment_id']
    store.set_follow(cid, 'source-a', enabled=False, expected_revision=1)
    assert store.sweep() == 1
    requests, before_tool = inference
    entered, release = threading.Event(), threading.Event()
    ticks = tmp_path / 'foreground-ticks'

    def hold_foreground():
        entered.set()
        release.wait(10)

    before_tool.append(hold_foreground)

    async def exercise(desc):
        async with websocket(tmp_path, desc) as ws:
            created = await rpc(ws, 'session.create', request_id='foreground', source='gui', toolsets=[])
            sid = created['result']['session_id']
            accepted = await rpc(ws, 'prompt.submit', session_id=sid, input_id='foreground', text='HOLD_FOREGROUND')
            assert accepted['result']['status'] == 'queued', accepted
            assert await asyncio.to_thread(entered.wait, 15), 'foreground did not reach inference'
            store.set_follow(cid, 'source-a', enabled=True, expected_revision=2)
            observed = _completed_polls(ticks)
            await async_wait_until(lambda: _completed_polls(ticks) >= observed + 2,
                                   what='idle polls during the held foreground turn')
            assert len(requests) == 1 and not store.progress_updates()
            release.set()
            updates = await async_wait_until(store.progress_updates, timeout=15, what='idle review after foreground')
            assert [update['source_session_id'] for update in updates] == ['source-a']

    try:
        with idle_daemon(tmp_path, 'foreground-idle', setup=_observe_idle_polls(ticks)) as desc:
            asyncio.run(exercise(desc))
    finally:
        release.set()
