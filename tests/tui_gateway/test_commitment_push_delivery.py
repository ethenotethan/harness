"""Actual ledger producers, owner policy, and private APNs request delivery."""
import json

import httpx
import pytest

from tests.tui_gateway.test_commitment_follow_rpc import owner_socket, portal_gateway
from tests.tui_gateway.test_commitment_idle import followed, idle_daemon, inference
from tests.tui_gateway.test_commitment_push import DEVICE
from tests.waiting import wait_until
from tui_gateway.commitments import CommitmentStore

# Pytest discovers these fixtures in this module; they're not direct Python calls.
__all__ = ['followed', 'inference']


@pytest.fixture
def tmp_path(tmp_path):
    home = tmp_path / 'commitment-e2e-private-delivery'
    home.mkdir(mode=0o700)
    return home


@pytest.mark.platforms('linux', 'macos')  # Daemon fixture uses POSIX signals.
def test_normal_gateway_sends_new_occurrences_once_across_restart(tmp_path, followed, inference):
    store, item = followed
    cid = item['commitment_id']
    home = tmp_path
    # Keep APNs and auth inert; leave normal boot, cron, Hank tool dispatch, queue and sender intact.
    wire = home / 'apns-requests.jsonl'
    setup = f'''
import httpx, json
from tui_gateway import apns_sender, private_push
apns_sender._config = lambda: {{'host': 'https://apns.invalid', 'bundle_id': 'unused'}}
apns_sender._auth_token = lambda _: 'synthetic'
def receive(request):
    with open({str(wire)!r}, 'a') as out:
        print(json.dumps([request.url.path, request.headers['apns-topic'], json.loads(request.content)]), file=out)
    return httpx.Response(200)
private_push._provider_client = lambda: httpx.Client(transport=httpx.MockTransport(receive))
'''
    def requests():
        return [json.loads(line) for line in wire.read_text().splitlines()] if wire.exists() else []

    def await_requests(count, label):
        try:
            wait_until(lambda: len(requests()) >= count, timeout=15, what='private provider requests')
        except AssertionError as exc:
            pytest.fail(f'{exc}; requests={requests()!r}; reminders={store.reminders()!r}; '
                        f'progress={store.progress_updates()!r}\n{(home / (label + ".log")).read_text()}')

    model_config = (home / 'config.yaml').read_bytes()
    with portal_gateway(home) as url, owner_socket(url) as call:
        assert call('push.register', **DEVICE)['result']['private_commitments']
        assert call('push.register', token='legacy')['result']['registered']
    # The adapter fixture installs its own inert model config; restore the loopback peer.
    (home / 'config.yaml').write_bytes(model_config)
    other = home.parent / 'commitment-e2e-private-other'
    with portal_gateway(other) as url, owner_socket(url) as call:
        assert call('push.register', **dict(DEVICE, token='9' * 64))['result']['private_commitments']
    assert not store.reminders() and not store.progress_updates()
    store.publish_progress(cid, 'source-a', 'manual', 'Not an idle alert')
    with idle_daemon(home, 'push-first', setup=setup):
        await_requests(2, 'push-first')
    first = requests()
    assert [path for path, _, _ in first] == ['/3/device/' + DEVICE['token']] * 2
    assert [topic for _, topic, _ in first] == [DEVICE['bundle_id']] * 2
    assert [payload for _, _, payload in first] == [
        {'aps': {'alert': {'title': 'Portal', 'body': body}},
         'portal_route': 'private_thread_v1', 'gateway_scope': DEVICE['gateway_scope'],
         'source_session_id': 'source-a'}
        for body in ('A followed commitment needs your attention.', 'A followed commitment was updated.')
    ]
    original = CommitmentStore(home).progress_updates()
    assert len(original) == 2 and original[1]['update_id'].startswith('idle-')
    assert store.sweep() == 0
    # A fresh due occurrence proves the restarted daemon drained the queue, not just that it booted.
    sentinel = store.capture('source-a', 'Review another synthetic timer')
    store.update(sentinel['commitment_id'], sentinel['revision'], {'revisit_at': 2.0, 'next_actor': 'user'})
    store.set_follow(sentinel['commitment_id'], 'source-a', enabled=True, expected_revision=0)
    with idle_daemon(home, 'push-restarted', setup=setup):
        await_requests(3, 'push-restarted')
    assert requests() == first + [first[0]]
    assert store.progress_updates() == original and len(store.reminders()) == 2


@pytest.mark.parametrize('action', ['muted_at_creation', 'mute_then_unmute', 'revoke_then_refollow', 'rotate', 'remove'])
def test_policy_fences_delivery_not_ledger(tmp_path, followed, monkeypatch, action):
    from tui_gateway import apns_sender, private_push

    store, item = followed
    cid = item['commitment_id']
    key = dict(commitment_id=cid, source_session_id='source-a')
    with portal_gateway(tmp_path) as url, owner_socket(url) as call:
        assert call('push.register', **DEVICE)['result']['private_commitments']
        assert call('commitments.push.get_mute', **key)['result'] == {'muted': False}
        if action == 'muted_at_creation':
            assert call('commitments.push.set_mute', **key, muted=True)['result']['muted']
        assert store.sweep() == 1
        if action == 'mute_then_unmute':
            assert call('commitments.push.set_mute', **key, muted=True)['result']['muted']
        if action in {'muted_at_creation', 'mute_then_unmute'}:
            assert not call('commitments.push.set_mute', **key, muted=False)['result']['muted']
        if action == 'revoke_then_refollow':
            assert not call('commitments.follow.revoke', **key, expected_revision=1)['result']['follow']['enabled']
            assert call('commitments.follow.opt_in', **key, expected_revision=2)['result']['follow']['enabled']
        if action == 'remove':
            params = {k: DEVICE[k] for k in ('installation_id', 'gateway_scope')}
            assert call('push.unregister', **params, registration_generation=2)['result']['removed']
        if action == 'rotate':
            assert call('push.register', **dict(DEVICE, token='8' * 64, registration_generation=2))['result']['private_commitments']
        assert any(r['commitment_id'] == cid for r in call('commitments.list')['result']['reminders'])
    monkeypatch.setattr(apns_sender, '_config', lambda: {'host': 'https://apns.invalid'})
    monkeypatch.setattr(apns_sender, '_auth_token', lambda _: 'synthetic')
    unexpected = []
    transport = httpx.MockTransport(lambda request: (unexpected.append(request), httpx.Response(200))[1])
    monkeypatch.setattr(private_push, '_provider_client', lambda: httpx.Client(transport=transport))
    assert private_push.deliver_pending(tmp_path) == 0
    assert not unexpected
    assert len(store.reminders()) == 1 and store.get_follow(cid, 'source-a')['enabled']
