"""Exercise Portal's authenticated /v1/ws path with only the model replaced."""
import asyncio
from contextlib import closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
import sqlite3
import threading
from typing import cast

import aiohttp

from tests.gateway.fixtures.local_recovery_probe import child_env, daemon
from tests.gateway.fixtures.shared_authority_peer import ModelPeer


class DelegatePeer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(('127.0.0.1', 0), DelegateModel)
        self.release, self.child_entered = threading.Event(), threading.Event()
        self.unexpected = []
        self.tool_result = None
        self.calls = 0


class DelegateModel(ModelPeer):
    def do_POST(self):
        peer = cast(DelegatePeer, self.server)
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = request['messages']
        tools = [tool['function']['name'] for tool in request.get('tools', []) if 'function' in tool]
        last = messages[-1]
        if last['role'] == 'tool':
            peer.tool_result = last['content']
            message = {'content': 'PARENT_FINISHED'}
            finish = 'stop'
        elif str(last['content']).startswith('PORTAL_BACKGROUND_PROMPT'):
            peer.child_entered.set()
            assert peer.release.wait(25), 'background provider gate timed out'
            message = {'content': 'BACKGROUND_FINISHED'}
            finish = 'stop'
        elif 'PORTAL_CHILD_GOAL' in str(last['content']) and 'delegate_task' not in tools:
            peer.child_entered.set()
            assert peer.release.wait(25), 'child provider gate timed out'
            message = {'content': 'CHILD_FINISHED'}
            finish = 'stop'
        elif '[ASYNC DELEGATION BATCH COMPLETE' in str(last['content']):
            message = {'content': 'NOTIFICATION_HANDLED'}
            finish = 'stop'
        elif str(last['content']).startswith('PORTAL_PARENT_PROMPT') and 'delegate_task' in tools:
            peer.calls += 1
            message = {'tool_calls': [{'index': 0, 'id': f'call_portal_worker_{peer.calls}', 'type': 'function',
                                       'function': {'name': 'delegate_task', 'arguments': json.dumps({
                                           'tasks': [{'goal': 'PORTAL_CHILD_GOAL', 'context': 'Return a fixture marker.'}]})}}]}
            finish = 'tool_calls'
        else:
            peer.unexpected.append((last['role'], str(last['content'])[:100], tools))
            message = {'content': 'UNEXPECTED_MODEL_REQUEST'}
            finish = 'stop'
        stream = request.get('stream')
        base = {'id': 'chatcmpl-portal', 'model': 'local-wire-stub', 'created': 1}
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if stream else 'application/json')
        self.end_headers()
        if stream:
            for delta, reason in [({'role': 'assistant', **message}, None), ({}, finish)]:
                chunk = {**base, 'object': 'chat.completion.chunk', 'choices': [
                    {'index': 0, 'delta': delta, 'finish_reason': reason}]}
                self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')
        else:
            self.wfile.write(json.dumps({**base, 'object': 'chat.completion', 'choices': [
                {'index': 0, 'message': {'role': 'assistant', **message}, 'finish_reason': finish}]}).encode())


class Wire:
    def __init__(self, ws):
        self.ws = ws
        self.events = []

    async def receive(self):
        frame = await self.ws.receive_json()
        if frame.get('method') == 'event':
            self.events.append(frame['params'])
        return frame

    async def rpc(self, method, **params):
        await self.ws.send_json({'jsonrpc': '2.0', 'id': method, 'method': method, 'params': params})
        async with asyncio.timeout(25):
            while (frame := await self.receive()).get('id') != method:
                pass
        assert 'error' not in frame, frame
        return frame['result']

    async def event(self, kind, predicate=lambda event: True):
        async with asyncio.timeout(25):
            while not (match := next((event for event in self.events
                                      if event['type'] == kind and predicate(event)), None)):
                await self.receive()
        self.events.remove(match)
        return match


def test_portal_delegate_persists_child_through_reconnect_and_restart(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir(mode=0o700)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    key = secrets.token_hex(32)
    peer = DelegatePeer()
    peer_url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'config.yaml').write_text(json.dumps({
        'model': {'provider': 'custom', 'default': 'local-wire-stub', 'base_url': peer_url,
                  'context_length': 131072},
        'gateway': {'platforms': {'api_server': {'enabled': True, 'port': port, 'host': '127.0.0.1'}},
                    'multiplex_profiles': False},
        'terminal': {'cwd': str(home)}, 'platform_toolsets': {'cli': ['delegation']},
        'delegation': {'toolsets': [], 'worktree_isolation': False},
        'auxiliary': {'title_generation': {'enabled': False}},
    }))
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=peer_url, API_SERVER_KEY=key,
               API_SERVER_ENABLED='true', API_SERVER_PORT=str(port), PYTHONUNBUFFERED='1')
    url = f'ws://127.0.0.1:{port}/v1/ws'

    def child_row(child):
        with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as db:
            return db.execute("SELECT parent_session_id, json_extract(model_config, '$._delegate_from') "
                              'FROM sessions WHERE id=?', (child,)).fetchone()

    async def launch():
        async with aiohttp.ClientSession() as client:
            try:
                async with client.ws_connect(url):
                    raise AssertionError('unauthenticated Portal socket upgraded')
            except aiohttp.WSServerHandshakeError as exc:
                assert exc.status == 401
            async with client.ws_connect(url, params={'api_key': key}) as ws:
                wire = Wire(ws)
                await wire.event('gateway.ready')
                parent = await wire.rpc('session.create', cwd=str(home))
                live, stored = parent['session_id'], parent['stored_session_id']
                children = []
                for _ in range(2):
                    peer.release.clear()
                    peer.child_entered.clear()
                    await wire.rpc('prompt.submit', session_id=live, text='PORTAL_PARENT_PROMPT')
                    try:
                        start = await wire.event('subagent.start')
                    except TimeoutError:
                        frames = [e for e in wire.events if e['type'] in {'error', 'message.complete'}]
                        raise AssertionError((frames, peer.unexpected)) from None
                    child, worker = (start['payload'][field] for field in ('child_session_id', 'subagent_id'))
                    assert await asyncio.to_thread(peer.child_entered.wait, 15), peer.unexpected
                    assert child_row(child) == (stored, stored)
                    assert start['session_id'] == live
                    peer.release.set()
                    complete = await wire.event('subagent.complete')
                    assert complete['session_id'] == live
                    assert complete['payload']['child_session_id'] == child
                    assert complete['payload']['subagent_id'] == worker
                    assert complete['payload']['summary'] == 'CHILD_FINISHED'
                    parent_done = await wire.event('message.complete', lambda e: e['payload'].get('text') == 'PARENT_FINISHED')
                    persisted = parent_done['payload']['persisted_turn']
                    await wire.event('message.complete', lambda e: e['payload'].get('text') == 'NOTIFICATION_HANDLED')
                    children.append((persisted['user_row_id'], persisted['final_assistant_row_id'], child, worker))
                return stored, children

    async def launch_background(stored):
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(url, params={'api_key': key}) as ws:
                wire = Wire(ws)
                parent = await wire.rpc('session.resume', session_id=stored)
                peer.release.clear()
                peer.child_entered.clear()
                live = parent['session_id']
                ack = await wire.rpc('prompt.background', session_id=live, text='PORTAL_BACKGROUND_PROMPT')
                child = ack['child_session_id']
                assert ack['parent_session_id'] == stored
                assert await asyncio.to_thread(peer.child_entered.wait, 15), peer.unexpected
                with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as db:
                    assert db.execute('SELECT parent_session_id, source FROM sessions WHERE id=?',
                                      (child,)).fetchone() == (stored, 'background')
                peer.release.set()
                done = await wire.event('background.complete')
                assert done['session_id'] == live
                assert done['payload'] == {**ack, 'text': 'BACKGROUND_FINISHED'}
                return child

    def insert_projection_fixtures(stored):
        # Exercise the cold wire projection with a legacy hidden system notice and a steer between
        # the second authored prompt and its tool rows, without changing what the model executed.
        with closing(sqlite3.connect(home / 'state.db')) as db, db:
            order, stamp = db.execute('SELECT display_order, timestamp FROM messages WHERE session_id=? '
                                      "AND role='user' AND content=? ORDER BY display_order DESC LIMIT 1",
                                      (stored, 'PORTAL_PARENT_PROMPT')).fetchone()
            db.execute('UPDATE messages SET display_order=display_order+2 WHERE session_id=? AND display_order>?',
                       (stored, order))
            db.executemany('INSERT INTO messages (session_id, role, content, timestamp, display_kind, '
                           "display_identity, display_order) VALUES (?, 'user', ?, ?, ?, ?, ?)", [
                               (stored, '[System: hidden fixture]', stamp, None, b'fixture-hidden', order + 1),
                               (stored, 'Steer fixture', stamp, 'steer', b'fixture-steer', order + 2),
                           ])

    async def reopen(stored, *, projection_fixtures=False, background=None):
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(url, params={'api_key': key}) as ws:
                wire = Wire(ws)
                parent_reply = await wire.rpc('session.resume', session_id=stored)
                messages = parent_reply['messages']
                assert all(m.get('text') != '[System: hidden fixture]' for m in messages)
                if projection_fixtures:
                    assert any(m.get('text') == 'Steer fixture' and m.get('display_kind') == 'steer' for m in messages)
                if background:
                    assert not any('PORTAL_BACKGROUND_PROMPT' in m.get('text', '') for m in messages)
                    background_reply = await wire.rpc('session.resume', session_id=background)
                    assert 'BACKGROUND_FINISHED' in json.dumps(background_reply['messages'])
                turns = [m for m in messages if m['role'] == 'user' and m['text'] == 'PORTAL_PARENT_PROMPT']
                tools = [m for m in messages if m.get('name') == 'delegate_task']
                assert len(turns) == len(tools) == 2
                assert turns[0]['row_id'] != turns[1]['row_id']
                restored = []
                for i, (turn, tool) in enumerate(zip(turns, tools), start=1):
                    assert tool['tool_call_id'] == f'call_portal_worker_{i}'
                    assert tool.get('attached_runs'), (tool, list(json.loads(peer.tool_result or '{}')))
                    assert tool['parent_turn_row_id'] == turn['row_id']
                    assert 'content' not in tool
                    [run] = tool['attached_runs']
                    assert run['task_index'] == 0
                    child_reply = await wire.rpc('session.resume', session_id=run['child_session_id'])
                    assert 'CHILD_FINISHED' in json.dumps(child_reply['messages'])
                    # First visible assistant answer after the tool row belongs to this
                    # turn in the fixture. Compare its durable identity, not answer text.
                    assistant = next(m for m in messages[messages.index(tool) + 1:]
                                     if m['role'] == 'assistant')
                    restored.append((turn['row_id'], assistant['row_id'], run['child_session_id'], run['subagent_id']))
                return restored

    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    try:
        with daemon(root, home, env, barrier=False) as (_, before):
            stored, children = asyncio.run(launch())
            background = asyncio.run(launch_background(stored))
            connected = asyncio.run(reopen(stored, background=background))
            assert connected == children
        insert_projection_fixtures(stored)
        with daemon(root, home, env, barrier=False) as (_, after):
            assert before['instance_id'] != after['instance_id']
            assert asyncio.run(reopen(stored, projection_fixtures=True, background=background)) == connected
        assert not peer.unexpected, peer.unexpected
    finally:
        peer.release.set()
        peer.shutdown()
        peer.server_close()
        thread.join(timeout=5)
