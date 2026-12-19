"""Форматы оркестраторов на временных проектах, реальный журнал и SSE Grafit."""
import argparse
import asyncio
from io import StringIO
import json
import sys

import pytest

from grafit import adapters, common, coordination, mcp_server, orchestration, webapp, workspace
from .test_routes import Graph


def _json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return str(path)


def _cli(*args):
    parser = argparse.ArgumentParser()
    adapters.register(parser.add_subparsers())
    options = parser.parse_args(args)
    options.fn(options)


@pytest.fixture
def projects(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('GRAFIT_ADAPTER', raising=False)
    monkeypatch.setattr(common, 'REGISTRY_PATH', tmp_path / 'registry.json')
    monkeypatch.setattr(common, 'META_PATH', tmp_path / 'meta.json')
    for name in ('data-bus', 'roadmap'):
        (tmp_path / name / 'src').mkdir(parents=True)
    common.save_registry({'data_bus': str(tmp_path / 'data-bus'), 'another_name': str(tmp_path / 'roadmap')})
    return _json(tmp_path / 'config/projects.json', {'projects': [
        {'id': 'data-bus', 'path': '~/data-bus', 'chatPrefix': 'data-bus-'},
        {'id': 'roadmap', 'path': '../roadmap', 'overview': {'sides': {'src/': 'front'}, 'lcov': 'coverage/lcov.info'}}]})


def _active(root, name, scope):
    tasks = root / '.opencode/tasks'
    _json(tasks / '.active.json', {'task': name, 'since': '2026-12-08T06:30:00.000Z', 'auto': True})
    (tasks / name).mkdir()
    (tasks / name / 'scope.txt').write_text(scope)


def test_graph_mapping_by_id_path_explicit_override_and_rebinding(projects, tmp_path):
    roots = workspace.load(projects)
    assert workspace.graph_names(roots, {'another_name', 'data_bus'}) == {
        'roadmap': 'another_name', 'data-bus': 'data_bus'}
    _json(common.META_PATH, {'another_name': {'nodes': 10, 'root': str(roots['roadmap'])}})
    indexes = orchestration.analyze(roots, {'roadmap': Graph()}, [])['indexes']
    assert indexes['roadmap']['nodes'] == 10
    assert indexes['roadmap']['graph'] == 'another_name'
    common.save_registry({'data_bus': str(roots['roadmap']), 'third': str(roots['roadmap'])})
    assert workspace.graph_names(roots) == {}
    manifest = _json(tmp_path / 'custom.json', {'projects': [{'id': 'roadmap', 'path': 'roadmap', 'graph': 'third'}]})
    assert workspace.graph_names(workspace.load(manifest)) == {'roadmap': 'third'}
    _json(common.META_PATH, {'third': {'root': str(roots['data-bus'])}})
    assert not workspace.graph_names(workspace.load(manifest))


def test_projects_cli_reads_actual_markers_preserves_exclusions_and_matches_contracts(projects, capsys):
    roots = workspace.load(projects)
    bus, ui = roots.values()
    (bus / 'src/orders.ts').write_text("router.get('/orders/:id', open)")
    (bus / 'src/generated').mkdir()
    (bus / 'src/generated/ignored.ts').touch()
    (ui / 'src/page.ts').write_text("fetch('/orders/1')")
    (ui / 'src/link.ts').symlink_to(bus / 'src/orders.ts')
    _active(bus, '2026-12-08-order', '# Files\n!src/generated/**\nsrc/**/*.ts\nsrc/generated/*\n')
    _active(ui, '2026-12-08-order', 'src/\n!.env*\n')
    assert workspace.active_ids(ui) == ['2026-12-08-order']
    _cli('active', '--workspace', projects, '--offline')
    result = json.loads(capsys.readouterr().out)
    assert [t['files'] for t in result['tasks']] == [['src/orders.ts'], ['src/page.ts']]
    assert result['conflicts'][0]['kind'] == 'semantic_dependency'
    assert result['order'] == ['data-bus:2026-12-08-order', 'roadmap:2026-12-08-order']
    assert result['indexes']['data-bus']['graph'] == 'data_bus'
    assert 'link.ts' not in json.dumps(result)


def test_active_rejects_only_bad_lines_and_expands_safe_templates(projects, capsys):
    roots = workspace.load(projects)
    bus, ui = roots.values()
    (bus / 'src/_env.demo.template').touch()
    (bus / 'src/_env.production').touch()
    (bus / 'src/private-key.example').touch()
    (bus / 'src/_env.example').mkdir()
    (bus / 'src/_env.example/hidden.ts').touch()
    _active(bus, 'release', '# Deploy\n\n_env.staging.example\nscripts/release-templates/_env.example\n'
            'src/**\n!src/skip.ts\nsrc/skip.ts\n../outside.ts\n.env.local\nbad:mask\n!.env*\n')
    _active(ui, 'release', 'secrets/keys.example\n!src/**\n')
    _cli('active', '--workspace', projects, '--offline')
    result = json.loads(capsys.readouterr().out)
    first, second = result['tasks']
    assert first['files'] == ['_env.staging.example', 'scripts/release-templates/_env.example',
                              'src/_env.demo.template']
    assert first['exclude'] == ['src/skip.ts', '.env*']
    assert [issue['line'] for issue in first['unresolved']] == [8, 9, 10]
    for issue in first['unresolved']:
        assert issue['reason'] == 'invalid_mask'
        assert all(word in issue['message'] for word in ('data-bus', 'release', str(issue['line'])))
    assert not second['files'] and second['unresolved'][0]['line'] == 1
    assert result['truncated'] and all(item['truncated'] for item in result['impact'].values())
    assert not result['conflicts']
    assert not any(unsafe in json.dumps(result) for unsafe in (
        'outside.ts', '.env.local', 'bad:mask', 'keys.example', 'hidden.ts', 'private-key', '_env.production'))


def test_active_usage_is_opt_in_and_scoped_to_workspace_graphs(projects, tmp_path, monkeypatch, capsys):
    log = tmp_path / 'usage.jsonl'
    monkeypatch.setattr(mcp_server, 'USAGE_LOG', log)
    log.write_text(''.join(json.dumps({'project': graph, 'tool': 'grafit_search', 'ok': True}) + '\n'
                           for graph in ('data_bus', 'another_name', 'other')))
    args = ('active', '--workspace', projects, '--offline', '--project', 'roadmap')
    _cli(*args)
    assert 'usage' not in json.loads(capsys.readouterr().out)
    _cli(*args, '--usage')
    assert json.loads(capsys.readouterr().out)['usage']['calls'] == 1


def test_mixed_scope_detects_uncreated_files_and_globs_before_work_starts(projects):
    roots = workspace.load(projects, ['roadmap'])
    _active(roots['roadmap'], 'provider', 'src/**/file-?.ts\n!src/skip/**\n')
    tasks = [{'task': name, 'agent': name, 'project': 'roadmap', 'files': [mask]} for name, mask in [
        ('new', 'src/file-a.ts'), ('outside', 'src/file-aa.ts'), ('ignore', 'src/skip/file-a.ts'),
        ('other', 'src/deep/file-[ab]*.ts'), ('excluded', 'src/skip/*.ts')]]
    report = orchestration.analyze(roots, {}, tasks, active=True)
    assert [(c['kind'], c['tasks'][1]) for c in report['conflicts'] if c['tasks'][0] == 'provider'] == [
        ('file', 'new'), ('scope', 'other')]
    assert all(not {'provider', 'other'} <= set(batch) for batch in report['batches'])


def test_broad_glob_reports_partial_and_still_guards_new_files(projects):
    roots = workspace.load(projects, ['roadmap'])
    for i in range(257):
        (roots['roadmap'] / 'src' / f'{i:03}.txt').touch()
    result = orchestration.analyze(roots, {}, [
        {'task': 'all', 'agent': 'a', 'project': 'roadmap', 'files': ['src/*']},
        {'task': 'new', 'agent': 'b', 'project': 'roadmap', 'files': ['src/new.txt']}])
    assert result['truncated'] and result['impact']['all']['truncated']
    assert result['conflicts'][0]['file'] == 'src/new.txt'


def test_external_adapter_nested_keys_and_multiple_tasks(projects, tmp_path, monkeypatch):
    manifest = _json(tmp_path / 'teams.json', {'org': {'repos': [
        {'repo': {'name': 'ui', 'root': 'roadmap'}, 'index': 'another_name'}]}})
    _json(tmp_path / 'roadmap/.team/jobs.json', {'running': [
        {'key': 'ui-a', 'owner': {'role': 'frontend'}, 'touch': ['src/*', '!src/client.js']},
        {'key': 'ui-b', 'owner': {'role': 'qa'}, 'touch': ['src/order.js', 'src/client.js']}]})
    monkeypatch.setenv('GRAFIT_ADAPTER', _json(tmp_path / 'adapter.json', {
        'projects': 'org.repos', 'id': 'repo.name', 'path': 'repo.root', 'graph': 'index',
        'active': '.team/jobs.json', 'items': 'running', 'task': 'key', 'agent': 'owner.role', 'files': 'touch'}))
    roots = workspace.load(manifest)
    result = orchestration.analyze(roots, {})
    assert [t['agent'] for t in result['tasks']] == ['frontend', 'qa']
    assert result['conflicts'] == [{'tasks': ['ui-a', 'ui-b'], 'kind': 'file', 'project': 'ui', 'file': 'src/order.js'}]
    _active(roots['ui'], 'local', 'src/worker.js')
    assert workspace.active_ids(roots['ui']) == ['local', 'ui-a', 'ui-b']


@pytest.mark.parametrize('data', [{}, {'task': '../other'}, {'task': ''}, {'task': 3}, 'not-an-object'])
def test_marker_rejects_malformed_and_unsafe_ids(projects, data):
    root = workspace.load(projects)['roadmap']
    _json(root / '.opencode/tasks/.active.json', data)
    with pytest.raises(ValueError):
        workspace.active_ids(root)


def test_symlinked_markers_and_scope_rejected(projects, tmp_path):
    root = workspace.load(projects)['roadmap']
    _active(root, 'plan', 'src/*.py')
    scope = root / '.opencode/tasks/plan/scope.txt'
    scope.rename(tmp_path / 'outside.txt')
    scope.symlink_to(tmp_path / 'outside.txt')
    with pytest.raises(ValueError):
        workspace.active_tasks({'ui': root})
    marker = root / '.opencode/tasks/.active.json'
    marker.unlink()
    marker.symlink_to(tmp_path / 'missing.json')
    with pytest.raises(ValueError):
        workspace.active_ids(root)


def test_registry_to_sse_to_rustel_feed_and_resolution(projects, tmp_path, monkeypatch, capsys):
    root = workspace.load(projects)['data-bus']
    reg = coordination.Registry(tmp_path / 'registry.sqlite', {'data_bus': root}, graphs={})
    reg.upsert({'project': 'data_bus', 'id': 'wide', 'files': ['src/**', '!src/debug/**']})
    reg.upsert({'project': 'data_bus', 'id': 'new', 'files': ['src/new.py']})
    assert reg.snapshot()['conflicts'][0]['tasks'] == ['new', 'wide']
    (root / 'src/new.py').write_text('no text from project')
    reg.poll()
    last = reg.events()[-1]['id']
    async def capture():
        class Web:
            registry = reg
            poll = reg.poll
        result = []
        source = webapp._events(Web(), 0)
        try:
            async for message in source:
                result.append(message)
                if message.startswith(f'id: {last}\n'):
                    return ''.join(result)
        finally:
            await source.aclose()
    data = asyncio.run(asyncio.wait_for(capture(), 4))
    original = {'v': 1, 'generatedAt': '2026-12-08T06:30:00.000Z', 'source': 'rustel-orchestrator', 'stale': False,
                'projects': [{'id': 'data-bus', 'pipeline': {'active': None,
                              'waitingHuman': [{'kind': 'accept', 'task': 'release'}]}}]}
    status = _json(tmp_path / 'status.json', original)
    output = tmp_path / 'dash/merged.json'
    monkeypatch.setattr(sys, 'stdin', StringIO(data + data))
    _cli('dashboard', '--format', 'rustel', '--status', status, '--output', str(output))
    feed = json.loads(output.read_text())
    project = feed['projects'][0]
    assert project['grafit']['conflicts'] == 1
    assert project['grafit']['contextStale'] == ['new']
    assert project['grafit']['lastEventId'] == last
    assert [r['task'] for r in project['pipeline']['waitingHuman']] == ['release', 'new', 'wide']
    assert not capsys.readouterr().out
    assert 'src/new.py' not in output.read_text() and 'no text' not in output.read_text()
    assert json.loads((tmp_path / 'status.json').read_text()) == original
    assert output.stat().st_mode & 0o777 == 0o644
    reg.remove('new')
    list(adapters.rustel(feed, adapters.events(StringIO(''.join(
        f'data: {json.dumps(event)}\n\n' for event in reg.events(last))))))
    assert project['grafit']['conflicts'] == 0
    assert project['grafit']['contextStale'] == []
    assert project['pipeline']['waitingHuman'] == [{'kind': 'accept', 'task': 'release'}]


def test_rustel_uses_latest_snapshot_without_losing_other_project_alerts(tmp_path):
    path = tmp_path / 'status.json'
    base = {'v': 1, 'projects': [{'id': 'api'}, {'id': 'shop'}]}
    _json(path, base)
    events = [{'id': i, 'project': name, 'at': '2026-12-08T06:30:00Z', 'type': 'context_stale', 'task_id': 'edit'}
              for i, name in enumerate(['api', 'shop'], 1)]
    output = adapters.rustel(path, events)
    assert next(output)['projects'][0]['grafit']['contextStale'] == ['edit']
    _json(path, {**base, 'generatedAt': '2026-12-08T06:31:00Z', 'stale': True})
    updated = next(output)
    assert updated['generatedAt'] == '2026-12-08T06:31:00Z' and updated['stale']
    assert [p['grafit']['lastEventId'] for p in updated['projects']] == [1, 2]


def test_dashboard_filters_fields_and_handles_multiline_keepalive_and_replay(monkeypatch, capsys):
    message = ': ping\r\n\r\nid: 5\r\ndata: {"at":1, "type":"context_stale",\r\n' \
              'data: "task_id":"edit", "project":"app", "files":["not-public"]}\r\n\r\n'
    monkeypatch.setattr(sys, 'stdin', StringIO(message + message))
    _cli('dashboard', '--format', 'sse')
    result = capsys.readouterr().out
    assert result.startswith('id: 5\nevent: context_stale\n')
    assert list(adapters.events(StringIO(message + message))) == [
        {'id': 5, 'at': '1970-01-01T00:00:01.000Z', 'type': 'context_stale', 'task_id': 'edit', 'project': 'app'}]
    assert 'not-public' not in result
