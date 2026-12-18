import asyncio
import hashlib
import json
import secrets

import httpx
import pytest

from grafit import common, webapp, web_service


@pytest.fixture
def projects(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    for attr, filename in [('HOME', ''), ('CONFIG_PATH', 'config.json'), ('REGISTRY_PATH', 'projects.json'),
                           ('META_PATH', 'meta.json')]:
        monkeypatch.setattr(common, attr, state / filename)
    roots = {n: tmp_path / n for n in ('shop', 'docs')}
    for n, parent in roots.items():
        parent.mkdir()
        (parent / 'config.py').write_text(f'import os\nkey = os.getenv("{n.upper()}_URL", "no-values-here")\n')
    common.save_registry({n: str(p) for n, p in roots.items()})
    return roots


def _request(app, url, *, body=None, token=None, method=None, host='localhost', headers=None):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f'http://{host}:6402') as c:
            if token:
                c.headers['Authorization'] = 'Bearer ' + token
            return await c.request(method or ('POST' if body is not None else 'GET'), '/api/v1/' + url,
                                   json=body, headers=headers)
    return asyncio.run(run())


def _access(tmp_path, *names):
    path = tmp_path / 'access.json'
    tokens = {n: secrets.token_urlsafe() for n in names}
    config = {n: {'projects': ['shop' if n != 'other' else 'docs'],
                  'write_sha256': [hashlib.sha256(tokens[n].encode()).hexdigest()]} for n in names}
    tokens['reader'] = secrets.token_urlsafe()
    config[names[0]]['read_sha256'] = [hashlib.sha256(tokens['reader'].encode()).hexdigest()]
    path.write_text(json.dumps({'workspaces': config}))
    return path, tokens


def test_scoped_api_blocks_other_projects_settings_and_workspace_drift(projects, tmp_path):
    config, t = _access(tmp_path, 'retail', 'other')
    app = webapp.create_app(access=config)
    assert _request(app, 'status').status_code == 401
    status = _request(app, 'status', token=t['retail']).json()
    assert [p['name'] for p in status['projects']] == ['shop'] and 'resources' not in status
    for body in ({'project': 'docs'}, {'project': 'shop', 'projects': ['docs']}, {'project': '../shop'}):
        assert _request(app, 'search', token=t['reader'], body=body).status_code == 403
    assert _request(app, 'pause', token=t['retail'], body={'paused': True}).status_code == 403
    assert _request(app, 'configure', token=t['retail'], body={'project': 'shop'}).status_code == 403
    assert _request(app, 'tasks', token=t['reader'], body={'project': 'shop'}).status_code == 403
    assert _request(app, 'events?after=-2', token=t['retail']).status_code == 400
    common.save_registry({'shop': str(projects['docs'])})
    assert _request(app, 'health', token=t['retail'], body={'project': 'shop'}).status_code == 403


def test_registry_is_durable_scoped_and_replays_only_new_events(projects, tmp_path):
    config, t = _access(tmp_path, 'one', 'two')
    app = webapp.create_app(access=config)
    body = {'id': 'url', 'agent': 'dev', 'project': 'shop', 'files': ['config.py'], 'ttl': 60}
    assert _request(app, 'tasks', token=t['one'], body=body).json()['id'] == 'url'
    # Reopening with the same grants must see the lease, not leak it to another workspace.
    app = webapp.create_app(access=config)
    assert _request(app, 'tasks', token=t['two']).json()['tasks'] == []
    assert _request(app, 'tasks', token=t['reader']).json()['tasks'][0]['files'] == ['config.py']
    assert _request(app, 'tasks/url', method='DELETE', token=t['reader']).status_code == 403
    ws = web_service.Workspace('one', ['shop'])
    offset = ws.registry.events()[-1]['id']
    assert _request(app, 'tasks/url', method='DELETE', token=t['one']).json()['removed']

    async def replay():
        stream = webapp._events(ws, offset)
        try:
            async for message in stream:
                if message.startswith('id:'):
                    return json.loads(message.split('data: ', 1)[1])
        finally:
            await stream.aclose()
    event = asyncio.run(asyncio.wait_for(replay(), 5))
    assert event['id'] > offset and event['type'] == 'task_removed' and event['task_id'] == 'url'


def test_ui_enforces_host_cookie_origin_and_preview(projects, monkeypatch):
    ui = web_service.Workspace('ui', ['shop'])
    app = webapp.create_app(ui=ui)
    monkeypatch.setattr(web_service, '_models', lambda: ['next'])
    assert _request(app, 'map').status_code == 403
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:6402') as client:
            assert (await client.get('/', headers={'host': 'untrusted.test'})).status_code == 403
            assert (await client.get('/')).status_code == 200
            url = '/api/v1/model'
            data = {'model': 'next', 'apply': True}
            assert (await client.post(url, json=data)).status_code == 403
            client.headers['X-Grafit'] = '1'
            assert (await client.post(url, json=data, headers={'origin': 'http://localhost:4000'})).status_code == 403
            assert (await client.post(url, json=data)).status_code == 400
            common.save_config({'model': 'current', 'dim': 768})
            assert (await client.post(url, json={'model': 'next'})).status_code == 200
            assert 'chosen_model' not in common.load_config()
            assert (await client.post(url, json=data)).status_code == 200
            assert common.load_config() == {'model': 'current', 'chosen_model': 'next', 'dim': 768}
            assert (await client.post(url, json=data)).status_code == 400
    asyncio.run(run())


def test_static_analysis_never_crosses_grant_or_returns_config_values(projects, tmp_path):
    config, t = _access(tmp_path, 'retail', 'other')
    app = webapp.create_app(access=config)
    response = _request(app, 'architecture', body={'project': 'shop', 'kinds': ['config']}, token=t['reader'])
    assert response.status_code == 200
    assert 'SHOP_URL' in response.text and 'no-values-here' not in response.text and 'DOCS_URL' not in response.text
    plan = {'project': 'shop', 'offline': True, 'tasks': [
        {'task': task, 'agent': task, 'project': 'shop', 'files': ['config.py']} for task in ('a', 'b')]}
    result = _request(app, 'orchestrate', body=plan, token=t['reader'])
    assert result.status_code == 200 and result.json()['conflicts']


def test_ambiguous_token_cannot_grant_two_scopes(projects, tmp_path):
    path, _ = _access(tmp_path, 'one', 'two')
    grants = json.loads(path.read_text())
    grants['workspaces']['two']['read_sha256'] = grants['workspaces']['one']['write_sha256']
    path.write_text(json.dumps(grants))
    with pytest.raises(ValueError, match='SHA-256'):
        webapp.create_app(access=path)


def test_switched_model_same_dimension_rejects_old_index():
    with pytest.raises(ValueError, match='model'):
        common.check_vectors('x', {'model': 'old', 'dim': 768}, {'model': 'new', 'dim': 768})
