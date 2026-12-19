"""Реальный CLI и MCP на двух локальных проектах без сервера, БД и Git."""
import asyncio
import json
import os
import subprocess
import sys

import pytest

from grafit import mcp_server, workspace


@pytest.fixture
def manifest(tmp_path):
    for folder in ('web', 'api'):
        (tmp_path / folder).mkdir()
    (tmp_path / 'web/orders.ts').write_text("fetch('/orders/42')")
    (tmp_path / 'api/routes.ts').write_text("router.get('/orders/:id', lookup)")
    path = tmp_path / 'projects.json'
    path.write_text(json.dumps({'projects': [{'id': 'app-ui', 'path': 'web'},
                                             {'id': 'orders', 'path': 'api'}]}))
    return path


def test_offline_clients_agree_on_conflict_and_existing_diagram(manifest, monkeypatch):
    payload = {'projects': ['app-ui', 'orders'], 'tasks': [
        {'task': 'move', 'agent': 'worker-a', 'project': 'orders', 'files': ['routes.ts'], 'change': 'rename'},
        {'task': 'list', 'agent': 'worker-b', 'project': 'app-ui', 'files': ['orders.ts']}],
        'architecture': {'app-ui': {'.': 'Screen'}, 'orders': {'routes.ts': 'Api'}}}
    monkeypatch.setenv('GRAFIT_HOME', str(manifest.parent / 'local'))
    monkeypatch.setenv('GRAFIT_PORT', '1')
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '0')
    monkeypatch.setenv('GRAFIT_TOOLS', 'orchestrator')
    completed = subprocess.run([sys.executable, '-m', 'grafit.cli', 'orchestrate', '--workspace',
                                str(manifest), '--offline'], input=json.dumps(payload), capture_output=True,
                               text=True, timeout=20, check=True)
    result = json.loads(completed.stdout)
    assert result['conflicts'][0]['kind'] == 'breaking_dependency'
    assert {n['module'] for n in result['overlay']['nodes']} == {'Screen', 'Api'}
    assert result['dependencies'][0]['from'] == 'list'
    assert not result['indexes']['orders']['available']
    monkeypatch.setenv('GRAFIT_WORKSPACE', str(manifest))
    answer = asyncio.run(mcp_server.mcp.call_tool('grafit_orchestrate', {**payload, 'offline': True}))
    content = answer[0] if isinstance(answer, tuple) else answer
    answer = json.loads(content[0].text)
    assert answer['conflicts'] == result['conflicts']
    assert 'usage' not in result and 'usage' not in answer
    with pytest.raises(ValueError):
        mcp_server.grafit_contracts(projects=['app-ui', 'elsewhere'])


def test_workspace_rejects_root_duplicate_ids_and_ambiguous_paths(manifest):
    for extra in [{'id': 'orders', 'path': 'web'}, {'id': 'other', 'path': '/'}, {'id': 'other', 'path': 'web'}]:
        manifest.write_text(json.dumps({'projects': [{'id': 'orders', 'path': 'web'}, extra]}))
        with pytest.raises(ValueError):
            workspace.load(str(manifest), ['orders', extra['id']])


def test_role_filter_limits_batch_as_well_as_individual_tools(tmp_path):
    code = '''from grafit import mcp_server as m
assert 'grafit_orchestrate' in m._TOOLS and 'grafit_feedback' not in m._TOOLS
assert 'grafit_batch' not in m._TOOLS and 'grafit_similar' not in m._TOOLS
'''
    subprocess.run([sys.executable, '-c', code], env={**os.environ, 'GRAFIT_TOOLS': 'orchestrator',
                   'GRAFIT_HOME': str(tmp_path)}, timeout=20, check=True)
