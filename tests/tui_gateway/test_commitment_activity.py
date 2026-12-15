"""Scheduled review evidence through the normal daemon's owner WebSocket."""
import json
import socket
import threading

import pytest

from hermes_state import SessionDB
from tests.tui_gateway import test_commitment_idle as idle_fixture
from tests.tui_gateway.test_commitment_follow_rpc import owner_socket
from tests.tui_gateway.test_commitment_idle import (
    _completed_polls, _observe_idle_polls, idle_daemon,
)
from tests.waiting import wait_until
from tui_gateway import forum_members

followed = idle_fixture.followed
inference = idle_fixture.inference


def _portal_startup():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    setup = ('import os\n'
             f'os.environ.update(API_SERVER_HOST="127.0.0.1", API_SERVER_PORT={str(port)!r}, '
             'API_SERVER_KEY="synthetic-portal-key")\n')
    return f'ws://127.0.0.1:{port}/v1/ws', setup


def _ledger(call, **scope):
    reply = call('commitments.list', **scope)
    assert 'result' in reply, reply
    return reply['result']


@pytest.mark.platforms('linux', 'macos')
def test_scheduled_review_activity_survives_daemon_restart(tmp_path, followed, inference):
    store, item = followed
    assert store.sweep() == 1
    cid = item['commitment_id']
    revision = store.get(cid)['revision']
    store.associate(cid, revision, 'source-b', 'timer', 'acceptance', [])
    original = store.get(cid)
    requests, before_tool = inference
    entered, release = threading.Event(), threading.Event()

    def hold_inference():
        entered.set()
        assert release.wait(15)

    before_tool.append(hold_inference)
    url, setup = _portal_startup()
    scope = {'source_session_id': 'source-a'}
    with idle_daemon(tmp_path, 'activity-first', setup=setup), owner_socket(url) as call:
        try:
            assert entered.wait(12), 'scheduled worker never reached inference'
            assert 'commitments.idle_attempts' in call('gateway.capabilities')['result']['capability_names']
            [running] = _ledger(call, **scope)['idle_attempts']
            assert running['source_session_id'] == 'source-a' and running['commitment_id'] == cid
            assert running['state'] == 'dispatched'
            assert running['finished_at'] is None and running['progress_update_id'] is None
            assert not _ledger(call, source_session_id='source-b')['idle_attempts']
            assert 'idle_attempts' not in _ledger(call)
        finally:
            release.set()

        def finished():
            [attempt] = _ledger(call, **scope)['idle_attempts']
            return attempt if attempt['finished_at'] else None

        attempt = wait_until(finished, timeout=15, what='finished review projected over WebSocket')
        assert attempt is not None
        [receipt] = _ledger(call, **scope)['progress_updates']
        assert attempt == {**running, 'state': 'progress_published', 'finished_at': attempt['finished_at'],
                           'progress_update_id': receipt['update_id']}
        assert running['started_at'] <= receipt['created_at'] <= attempt['finished_at']
        assert running['id'] == receipt['update_id']
        tool_results = [json.loads(m['content']) for r in requests for m in r['messages']
                        if m.get('tool_call_id') == 'call_2']
        assert tool_results == [{'progress_update': receipt}]
        assert store.get(cid) == original

    with idle_daemon(tmp_path, 'activity-successor', setup=setup), owner_socket(url) as call:
        assert _ledger(call, **scope)['idle_attempts'] == [attempt]
        assert not _ledger(call, source_session_id='source-b')['idle_attempts']
        assert _ledger(call, **scope)['progress_updates'] == [receipt]
        current = store.get(cid)
        store.update(cid, current['revision'], {'revisit_at': 2.0, 'next_action': 'No observable milestone'})

        def silent():
            attempts = _ledger(call, **scope)['idle_attempts']
            return attempts if len(attempts) == 2 and attempts[0]['finished_at'] else None

        attempts = wait_until(silent, timeout=15, what='fresh silent review after restart')
        assert attempts is not None
        newer, replay = attempts
        assert replay == attempt and newer['id'] != replay['id']
        assert newer['state'] == 'finished_without_progress' and newer['progress_update_id'] is None
        assert _ledger(call, **scope)['progress_updates'] == [receipt]
        assert len(requests) == 3  # Two for the first tool turn, one for the new silent due occurrence.
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        assert not db.get_messages('source-a') and not db.get_messages('source-b')


@pytest.mark.platforms('linux', 'macos')
def test_review_activity_requires_owner_and_tracks_in_flight_revocation(tmp_path, followed, inference):
    store, item = followed
    cid = item['commitment_id']
    assert store.sweep() == 1
    forum_members.create_account('otheradmin', 'Forum Admin', 'synthetic-password', role='admin')
    admin = forum_members.login('otheradmin', 'synthetic-password')
    assert admin is not None
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        db.create_session('child', 'gui', parent_session_id='source-a')
    requests, before_tool = inference
    entered, release = threading.Event(), threading.Event()

    def hold_inference():
        entered.set()
        assert release.wait(20)

    before_tool.append(hold_inference)
    url, setup = _portal_startup()
    scope = {'source_session_id': 'source-a'}
    with idle_daemon(tmp_path, 'activity-revoke', setup=setup), owner_socket(url) as call:
        try:
            assert entered.wait(12)
            with owner_socket(url, admin[1]) as other:
                assert 'commitments.idle_attempts' not in other('gateway.capabilities')['result']['capability_names']
                assert other('commitments.list', **scope)['error']['code'] == 4403
                assert 'idle_attempts' not in _ledger(other)
            for bad_source in ('public', 'child', 'unknown', ' '):
                assert call('commitments.list', source_session_id=bad_source)['error']['code'] == 4001
            changed = call('commitments.follow.revoke', **scope, commitment_id=cid, expected_revision=1)
            assert changed['result']['follow']['enabled'] is False
        finally:
            release.set()

        def revoked():
            [attempt] = _ledger(call, **scope)['idle_attempts']
            return attempt if attempt['finished_at'] else None

        attempt = wait_until(revoked, timeout=15, what='revoked review finished')
        assert attempt is not None and attempt['state'] == 'authorization_lost'
        assert attempt['progress_update_id'] is None and not _ledger(call, **scope)['progress_updates']
        [tool_error] = [json.loads(m['content']) for r in requests for m in r['messages']
                        if m.get('tool_call_id') == 'call_2']
        assert 'error' in tool_error


@pytest.mark.platforms('linux', 'macos')
def test_reservation_and_reminder_are_not_dispatch_evidence(tmp_path, followed, inference):
    store, item = followed
    assert store.sweep() == 1
    assert store.claim_idle(item['commitment_id'], 'source-a', 1) is not None
    url, setup = _portal_startup()
    ticks = tmp_path / 'reservation-polls'
    with idle_daemon(tmp_path, 'activity-reservation', setup=setup + _observe_idle_polls(ticks)), owner_socket(url) as call:
        wait_until(lambda: _completed_polls(ticks) >= 2, what='scheduler skipped already reserved occurrence')
        snapshot = _ledger(call, source_session_id='source-a')
        assert len(snapshot['reminders']) == 1 and not snapshot['idle_attempts'] and not inference[0]


@pytest.mark.platforms('linux', 'macos')
def test_crashed_scheduled_review_is_not_completed_or_retried(tmp_path, followed, inference):
    store, _ = followed
    assert store.sweep() == 1
    requests, before_tool = inference
    entered, release = threading.Event(), threading.Event()

    def hold_inference():
        entered.set()
        release.wait(20)

    before_tool.append(hold_inference)
    url, setup = _portal_startup()
    scope = {'source_session_id': 'source-a'}
    try:
        with idle_daemon(tmp_path, 'activity-crash', setup=setup, crash=True), owner_socket(url) as call:
            assert entered.wait(12)
            [before] = _ledger(call, **scope)['idle_attempts']
            assert before['state'] == 'dispatched' and before['finished_at'] is None
    finally:
        release.set()
    ticks = tmp_path / 'after-crash-polls'
    with idle_daemon(tmp_path, 'activity-after-crash', setup=setup + _observe_idle_polls(ticks)), owner_socket(url) as call:
        wait_until(lambda: _completed_polls(ticks) >= 2, what='successor polls after crashed dispatch')
        snapshot = _ledger(call, **scope)
        assert snapshot['idle_attempts'] == [before]
        assert not snapshot['progress_updates'] and len(requests) == 1
