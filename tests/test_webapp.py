import asyncio
import hashlib
import json
import secrets
import time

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
    for role in ('reader', 'retail'):
        assert _request(app, 'quality', token=t[role], body={'project': 'shop'}).status_code == 403
        assert _request(app, 'feedback', token=t[role], body={'project': 'shop'}).status_code == 403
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


def test_map_does_not_promote_contract_name_collisions_to_dependencies(projects):
    (projects['shop'] / 'client.ts').write_text('bus.emit("error", err); bus.emit("ready");\n'
                                               'import {ErrorMessage} from "./shared";\n'
                                               'fetch("/health"); fetch("https://external.invalid/health");')
    (projects['docs'] / 'shared.ts').write_text('worker.on("error", fail); worker.on("ready", start);\n'
                                               'export interface ErrorMessage { text: string }\n'
                                               'app.get("/health", check);')
    (projects['shop'] / 'client.test.ts').write_text('fetch("http://docs/health");')
    ws = web_service.Workspace('ui', ['shop', 'docs'])
    assert {row['relation'] for row in web_service.contracts.links(projects)} == {'dto', 'ws', 'http'}
    assert ws.project_map() == {'nodes': [{'name': 'shop'}, {'name': 'docs'}], 'edges': []}


def test_map_requires_address_and_route_and_counts_broker_subscribers_as_consumers(projects):
    (projects['shop'] / 'client.ts').write_text('const api = axios.create({baseURL:"https://docs/api"});\n'
                                               'api.get("/pages/1"); fetch("http://127.0.0.1:8080/api/pages/2");\n'
                                               'fetch("http://docs:8081/api/pages/3"); fetch("http://docs/missing");\n'
                                               'app.get("/api/pages/1", local); consumer.subscribe("docs.published");')
    (projects['docs'] / 'api.ts').write_text('app.get("/api/pages/:id", show); app.listen(8080);\n'
                                            'producer.send("docs.published", event);')
    (projects['docs'] / 'Program.cs').write_text('app.Run("http://docs:8080");')
    ws = web_service.Workspace('ui', ['shop', 'docs'])
    assert ws.project_map()['edges'] == [
        {'source': 'shop', 'target': 'docs', 'label': 'http', 'count': 2},
        {'source': 'shop', 'target': 'docs', 'label': 'kafka', 'count': 1}]
    # Another project listening on the same local port makes that address ambiguous.
    (projects['shop'] / 'server.ts').write_text('app.listen(8080);')
    assert ws.project_map()['edges'] == [
        {'source': 'shop', 'target': 'docs', 'label': 'http', 'count': 1},
        {'source': 'shop', 'target': 'docs', 'label': 'kafka', 'count': 1}]


def test_map_matches_named_http_clients_only_with_remote_method_and_route(projects):
    (projects['docs'] / 'api.cs').write_text('app.MapGet("/pages/{id}", Read); app.MapGet("/local", Local);')
    (projects['shop'] / 'DocsQueryClient.cs').write_text('''
        await http.GetJsonAsync<Page>(string.Create(CultureInfo.InvariantCulture, $"pages/{id:D}"), ct);
        await http.GetAsync("https://other.invalid/pages/1");
        await http.PostAsync("/pages/1", data);
        await http.GetAsync("/local");
        app.MapGet("/local", Read);
    ''')
    (projects['shop'] / 'DocstoreClient.cs').write_text('await http.GetAsync("/pages/1");')
    ws = web_service.Workspace('ui', ['shop', 'docs'])
    assert ws.project_map()['edges'] == [{'source': 'shop', 'target': 'docs', 'label': 'http', 'count': 1}]


def test_map_matches_read_context_to_owner_by_schema_and_distinct_tables(projects):
    (projects['shop'] / 'Reports.cs').write_text('''
        class DocsReadDbContext(DbContextOptions<DocsReadDbContext> options) : DbContext(options) {
            void Map() {
                b.ToTable("pages", "Docs");
                b.ToTable("pages", "Docs");
                b.ToTable("authors", "Docs");
                b.ToTable("drafts", "Docs");
                b.ToTable("notes", "Docs");
                b.ToTable("events", "Docs");
                b.ToTable("users", "public");
                b.ToTable("roles");
                // b.ToTable("comments", "Docs");
            }
        }
        class OtherReadDbContext : DbContext { void Map() { b.ToTable("comments", "Docs"); } }
    ''')
    config = projects['docs'] / 'Tables.cs'
    config.write_text('''
        void Configure(EntityTypeBuilder<Page> b) {
            b.ToTable("pages", "Docs");
            b.ToTable("authors", "Docs");
            b.ToTable("drafts", "Other");
            b.ToTable("comments", "Docs");
            b.ToTable("users", "public");
            b.ToTable("roles");
        }
        void Unrelated() { b.ToTable("notes", "Docs"); }
    ''')
    (projects['docs'] / 'EventsTests.cs').write_text(
        'void Configure(EntityTypeBuilder<Event> b) { b.ToTable("events", "Docs"); }')
    ws = web_service.Workspace('ui', ['shop', 'docs'])
    assert ws.project_map()['edges'] == [{'source': 'shop', 'target': 'docs', 'label': 'db', 'count': 2}]
    config.unlink()
    assert ws.project_map()['edges'] == []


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


def test_feedback_limits_every_result_to_local_grants_and_filters_pages(projects, monkeypatch):
    from grafit import feedback
    monkeypatch.setenv('GRAFIT_FEEDBACK', '1')
    for project, agent in [('shop', 'Claude'), ('docs', 'other')]:
        issue = feedback.report(project, 'grafit_search', 'ranking', 'Слишком низкая позиция',
                                agent=agent, file='config.py', line=2)
        feedback.task_feedback(project, 'ranking', 'completed', 4, agent=agent, suggestions=[f'Предложение: {agent}'])
        feedback.implicit(project, 'grafit_search', 'parser_partial_py', agent=agent)
        feedback.record_check(issue['id'], project, 'confirmed', f'Проверка: {agent}')
    feedback.report('shop', 'grafit_impact', 'wrong_dependency', 'Не вызывается', agent='OMP')
    app = webapp.create_app(ui=web_service.Workspace('ui', ['shop']))

    async def run():
        url = '/api/v1/feedback'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost:6402') as client:
            await client.get('/')
            client.headers['X-Grafit'] = '1'
            for invalid in ({'project': 'docs'}, {'project': ['shop', 'docs']}, {'projects': ['docs']}):
                assert (await client.post(url, json=invalid)).status_code == 403
            for invalid in ({'offset': -1}, {'days': True}, {'limit': 0}):
                assert (await client.post(url, json=invalid)).status_code == 400
            page = await client.post(url, json={'limit': 1})
            assert page.status_code == 200
            first = page.json()
            assert first['total'] == first['summary']['reports'] == 2
            assert first['summary']['tasks'] == 1 and first['summary']['implicit'] == {'parser_partial_py': 1}
            assert first['signal_labels']['parser_partial_py'] == 'Неполный разбор: py'
            tasks = (await client.post(url, json={'view': 'tasks'})).json()
            assert tasks['total'] == 1 and tasks['items'][0]['suggestions'] == ['Предложение: Claude']
            denied = await client.post(url, json={'view': 'tasks', 'project': 'docs'})
            assert denied.status_code == 403
            assert (await client.post(url, json={'view': 'tasks', 'agent': 'other'})).json()['total'] == 0
            assert first['next_offset'] == 1 and len(first['items']) == 1
            second = (await client.post(url, json={'limit': 1, 'offset': first['next_offset']})).json()
            assert second['next_offset'] is None and second['items'][0]['id'] != first['items'][0]['id']
            data = {'project': 'shop', 'days': 7, 'agent': 'Claude', 'category': 'ranking', 'status': 'confirmed'}
            result = await client.post(url, json=data)
            assert 'other' not in result.text and 'docs' not in result.text
            filtered = result.json()
            assert filtered['summary']['confirmed'] == filtered['total'] == 1
            item = filtered['items'][0]
            assert item['count'] == 1 and item['projects'] == ['shop']
            assert item['examples'][0]['file'] == 'config.py' and item['history'][-1]['reason'] == 'Проверка: Claude'
            assert (await client.post(url, json={**data, 'version': '0.0.0'})).json()['total'] == 0
    asyncio.run(run())


def test_feedback_all_projects_includes_multiple_granted_roots(projects, monkeypatch):
    from grafit import feedback
    monkeypatch.setenv('GRAFIT_FEEDBACK', '1')
    for project in projects:
        feedback.report(project, 'grafit_search', 'ranking', 'Слишком низкая позиция', agent='Claude')
    ui = web_service.Workspace('ui', list(projects))
    assert ui.dispatch('POST', 'feedback', {'project': ''}, 'local')['summary']['reports'] == 2
    assert ui.dispatch('POST', 'feedback', {'project': 'shop'}, 'local')['summary']['reports'] == 1


def test_quality_filters_metrics_checks_real_files_and_separates_declared_from_observed(projects, monkeypatch):
    from grafit import mcp_server, reports
    from grafit._role_access import record
    from tests.test_insights import _Graph, _git

    root = projects['shop']
    _git(root, 'init', '-q')
    (root / 'new.py').write_text('def new(): pass\n')
    (root / '.mcp.json').write_text(json.dumps({'mcpServers': {
        'grafit': {'command': 'grafit', 'args': ['mcp']}, 'other': {'command': 'private-command'}}}))
    agents = root / '.claude' / 'agents'
    agents.mkdir(parents=True)
    (agents / 'dev.md').write_text('---\nname: dev\ntools: Read, mcp__grafit__grafit_search\n---\n')
    common.save_meta('shop', root=str(root), short='a342', source_sha='missing', nodes=3, edges=2)
    search = {'tool': 'grafit_search', 'project': 'shop', 'ms': 120, 'ok': True,
              'timings_ms': {'queue': 20, 'db': 100}}
    usage = [search, dict(search, ok=False, error_code='timeout', ms=900),
             dict(search, project='docs', ms=5000), dict(search, project='shop,docs', ms=8000)]
    (common.HOME / 'usage.jsonl').write_text('\n'.join(map(json.dumps, usage)) + '\n')
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    reports.feedback('shop', 'private-question', 'private-node', True)
    reports.feedback('docs', 'unrelated', 'private-node', False)
    signals = common.HOME / 'signals'
    signals.mkdir()
    votes = [{'pair': 'private-pair', 'project': 'shop', 'duplicate': False},
             {'pair': 'other', 'project': 'docs', 'duplicate': True}]
    (signals / 'duplicates.jsonl').write_text('\n'.join(map(json.dumps, votes)))
    graph = _Graph(answers={'DISTINCT n.source_file': [('config.py',)]})
    monkeypatch.setattr(mcp_server, '_workspace_graphs', lambda roots, *, required: {'shop': graph})
    app = webapp.create_app(ui=web_service.Workspace('ui', ['shop']))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost:6402') as client:
            await client.get('/')
            client.headers['X-Grafit'] = '1'
            url = '/api/v1/quality'
            for invalid in ({'project': 'docs'}, {'project': 'shop', 'projects': ['docs']}, {'project': '../shop'}):
                assert (await client.post(url, json=invalid)).status_code == 403
            result = await client.post(url, json={'project': 'shop'})
            assert result.status_code == 200
            data = result.json()
            assert str(root) not in result.text and 'private-command' not in result.text
            metrics = data['metrics']
            assert metrics['calls'] == 2 and metrics['errors_by_tool']['grafit_search']['timeout'] == 1
            assert metrics['latency']['grafit_search']['max_ms'] == 900
            assert metrics['error_reasons']['timeout'] and metrics['latency']['grafit_search']['phases']['db']['p95_ms'] == 100
            assert metrics['usefulness']['explicit']['share'] == 1
            assert metrics['usefulness']['duplicates']['share'] == 1
            assert 'private-node' not in result.text and 'private-pair' not in result.text
            index = data['index']
            assert index['availability'] == 'loaded' and index['stale']
            assert index['coverage']['indexed'] == 1 and index['coverage']['missing'] >= 1
            role = next(row for row in data['roles'] if row['client'] == 'claude' and row['role'] == 'dev')
            assert role['config'] == 'configured' and role['runtime'] == 'unverified'
            evidence = common.HOME / 'evidence.json'
            evidence.write_text(json.dumps({'client': 'claude', 'role': 'dev', 'session': 'private-session',
                                            'root': str(root), 'tools': ['mcp__grafit__grafit_search'],
                                            'complete': True, 'observed_at': time.time()}))
            record(root, 'claude', 'dev', 'private-session', evidence)
            observed = await client.post(url, json={'project': 'shop'})
            role = next(row for row in observed.json()['roles'] if row['client'] == 'claude' and row['role'] == 'dev')
            assert role['runtime'] == 'verified' and role['available'] == 1 and 'private-session' not in observed.text
    asyncio.run(run())


def test_quality_retains_local_data_during_database_outage(projects, monkeypatch):
    from grafit import mcp_server
    from redis.exceptions import ConnectionError

    def offline(roots, *, required):
        raise ConnectionError('private-host')
    monkeypatch.setattr(mcp_server, '_workspace_graphs', offline)
    report = web_service.Workspace('ui', ['shop']).dispatch('POST', 'quality', {'project': 'shop'}, 'local')
    assert report['index']['availability'] == 'unavailable' and report['index']['coverage'] is None
    assert report['metrics']['calls'] == 0 and 'private-host' not in json.dumps(report)


def test_graph_alias_outside_grant_cannot_substitute_missing_index(projects, monkeypatch):
    from types import SimpleNamespace
    registry = common.load_registry()
    common.save_registry({**registry, 'alias': registry['shop']})
    db = SimpleNamespace(connection=SimpleNamespace(execute_command=lambda command: ['alias']))
    monkeypatch.setattr(common, 'connect', lambda host, port: db)
    workspace = web_service.Workspace('ui', ['shop'])
    quality = workspace.dispatch('POST', 'quality', {'project': 'shop'}, 'local')
    assert quality['index']['availability'] == 'missing'
    with pytest.raises(ValueError):
        workspace.dispatch('POST', 'flow', {'project': 'shop', 'source': 'widget'}, 'read')


def test_configure_cannot_apply_or_reuse_preview_after_task_appears(projects):
    root = projects['shop']
    workspace = web_service.Workspace('ui', ['shop'])
    params = {'project': 'shop', 'client': 'claude', 'include': True}
    preview = workspace.dispatch('POST', 'configure', params, 'local')
    assert preview['changed'] and not preview['blocked']
    tasks = root / '.opencode' / 'tasks'
    tasks.mkdir(parents=True)
    active = tasks / '.active.json'
    active.write_text('{"task":"demo"}')
    apply = dict(params, apply=True)
    blocked = workspace.dispatch('POST', 'configure', apply, 'local')
    assert blocked['blocked'] and not blocked['deferred']
    assert not (root / 'CLAUDE.md').exists() and not (root / '.mcp.json').exists()
    active.unlink()
    with pytest.raises(ValueError, match='предпросмотр'):
        workspace.dispatch('POST', 'configure', apply, 'local')
    workspace.dispatch('POST', 'configure', params, 'local')
    with pytest.raises(ValueError, match='предпросмотр'):
        workspace.dispatch('POST', 'configure', dict(apply, include=False), 'local')
    workspace.dispatch('POST', 'configure', apply, 'local')
    assert (root / '.grafit' / 'CLAUDE.md').is_file() and '@' in (root / 'CLAUDE.md').read_text()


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
