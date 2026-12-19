import argparse
import json
import time

import pytest

from grafit import common, installer, readiness
from grafit._mcp_probe import candidate, probe
from grafit._role_access import record


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path / 'state')
    monkeypatch.setenv('GRAFIT_TOOLS', 'all')
    project = tmp_path / 'project'
    project.mkdir()
    return project


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


@pytest.fixture
def claude(root, monkeypatch):
    put(root, '.mcp.json', {'mcpServers': {'grafit': {'command': 'grafit', 'args': ['mcp']}}})
    put(root, 'CLAUDE.md', '# Workspace\n\n## Grafit (MCP): межпроектные контракты\n\n'
        '- **Grafit 0.3.0.** Сверь корень. private-project-text\n'
        '- Для оркестратора: `grafit_orchestrate`.\n')
    monkeypatch.setattr(installer, '__version__', '0.3.1')
    monkeypatch.setattr(readiness, 'probe', lambda *a, **kw: dict(status='verified', graph='ready', embed='verified'))
    monkeypatch.setattr(readiness, '_client_check', lambda *a: dict(status='verified', tools={'grafit_orchestrate'}))
    return root


@pytest.mark.parametrize('as_json', [False, True])
def test_unknown_claude_role_suggests_main_chat_without_granting_it(claude, capsys, as_json):
    parser = argparse.ArgumentParser()
    parser.set_defaults(host='localhost', port=6399)
    readiness.register(parser.add_subparsers())
    args = parser.parse_args(['readiness', str(claude), '--client', 'claude', '--role', 'orchestrator']
                             + (['--json'] if as_json else []))
    with pytest.raises(SystemExit) as exc:
        args.fn(args)
    assert exc.value.code == 1
    text = capsys.readouterr().out
    assert 'private-project-text' not in text
    assert 'grafit readiness --client claude --role default' in text
    assert '.claude/agents/orchestrator.md' in text and 'CLAUDE.md' in text
    if as_json:
        result = json.loads(text)
        assert not result['ok'] and result['error'] == 'role_or_client_missing'
        assert result['available_roles'] == {'claude': ['default']} and not result['roles']
        assert result['instructions'] == 'unmanaged'
        assert result['instruction_details']['versions'] == {'CLAUDE.md': '0.3.0'}
    else:
        assert 'NOT READY' in text and 'instructions: unmanaged' in text


def test_claude_main_and_named_profiles_do_not_share_grants(claude):
    put(claude, '.claude/agents/coord.md', '---\nname: orchestrator\ntools: Read\n---\n')
    selection = dict(client='claude', require=['grafit_orchestrate'])
    main = readiness.diagnose(claude, role='default', **selection)
    assert main['ok'] and main['roles'][0]['runtime'] == 'unverified'
    assert not readiness.diagnose(claude, role='default', session='chat', **selection)['ok']
    agent = readiness.diagnose(claude, role='orchestrator', **selection)
    assert not agent['ok'] and agent['roles'][0]['tools']['grafit_orchestrate']['reason'] == 'role_allowlist'
    put(claude, '.claude/settings.json', {'permissions': {'deny': ['mcp__grafit']}})
    denied = readiness.diagnose(claude, role='default', **selection)
    assert not denied['ok'] and denied['roles'][0]['access'] == 'denied'


def test_workspace_and_agent_do_not_override_or_leak_into_the_client_probe(claude):
    env = dict(GRAFIT_TOOLS='orchestrator', GRAFIT_WORKSPACE='private-workspace.json',
               GRAFIT_AGENT_ID='private-agent')
    server = {'mcpServers': {'grafit': {'command': 'grafit', 'args': ['mcp'], 'env': env}}}
    put(claude, '.mcp.json', server)
    invocations = {}
    row, = readiness.role_access(claude, 'claude', 'default', invocations=invocations)
    assert invocations == {'claude': ('grafit', 'orchestrator')}
    assert row['tools']['grafit_orchestrate']['access'] == 'allowed'
    assert row['tools']['grafit_confirm']['access'] == 'denied'
    assert 'private-' not in json.dumps(row)
    env['GRAFIT_HOME'] = '/other/registry'
    put(claude, '.mcp.json', server)
    result = readiness.diagnose(claude, client='claude', role='default')
    assert not result['ok'] and result['roles'][0]['config'] == 'unsupported'


def test_explicit_default_profile_is_not_overwritten(claude):
    put(claude, '.claude/agents/default.md', '---\ntools: Read\n---\n')
    result = readiness.diagnose(claude, client='claude', role='default')
    assert not result['ok'] and result['roles'][0]['access'] == 'denied'


def test_claude_requires_its_own_rules_and_accepts_managed_patch(claude, monkeypatch):
    (claude / 'CLAUDE.md').rename(claude / 'AGENTS.md')
    assert readiness.diagnose(claude, client='claude')['instructions'] == 'missing'
    monkeypatch.setattr(installer, '__version__', '0.3.0')
    installer.configure(claude, 'claude', apply=True, include=True)
    monkeypatch.setattr(installer, '__version__', '0.3.1')
    result = readiness.diagnose(claude, client='claude', role='default')
    assert result['ok'] and result['instructions'] == 'outdated'


def test_unmanaged_rules_do_not_hide_broken_managed_digest(claude):
    source = (claude / 'CLAUDE.md').read_text()
    installer.configure(claude, 'claude', apply=True, include=True)
    put(claude, '.grafit/CLAUDE.md', source)
    result = readiness.diagnose(claude, client='claude', role='default')
    assert not result['ok'] and result['instructions'] == 'modified'
    assert 'private-project-text' not in json.dumps(result)
    put(claude, 'CLAUDE.md', source + '<!-- grafit:end -->\n')
    result = readiness.diagnose(claude, client='claude', role='default')
    assert not result['ok'] and result['instructions'] == 'modified'


def test_project_rules_are_read_only_and_require_a_compatible_release(claude):
    rules = claude / 'CLAUDE.md'
    original = rules.read_bytes()
    assert installer.instruction_status(claude, '0.3.0')['status'] == 'unmanaged'
    incompatible = installer.instruction_status(claude, '0.4.0')
    assert not incompatible['ok'] and incompatible['status'] == 'incompatible'
    installer.update_instructions(claude, apply=True)
    assert rules.read_bytes() == original
    put(claude, 'CLAUDE.md', '# History\n- **Grafit 0.3.0.**\n')
    result = readiness.diagnose(claude, client='claude', role='default')
    assert not result['ok'] and result['instructions'] == 'missing'


def test_claude_deny_overrides_grants_and_server_profile(root):
    put(root, '.mcp.json', {'mcpServers': {'grafit': {'command': 'grafit', 'args': ['mcp'],
                                                        'env': {'GRAFIT_TOOLS': 'search,status'}}}})
    put(root, '.claude/settings.local.json', {'permissions': {'deny': ['mcp__grafit__grafit_status']}})
    put(root, '.claude/agents/dev.md', '---\ntools: Read, mcp__grafit__*\n---\n')
    put(root, '.claude/agents/docs.md', '---\ntools: Read, Bash\n---\nUse grafit_search')
    rows = {r['role']: r for r in readiness.role_access(root, 'claude')}
    assert rows['docs']['access'] == 'denied'
    assert rows['dev']['access'] == 'partial'
    assert rows['dev']['tools']['grafit_status']['reason'] == 'explicit_deny'
    assert rows['dev']['tools']['grafit_tests']['reason'] == 'server_profile'
    assert rows['dev']['tools']['grafit_search']['access'] == 'allowed'
    assert rows['dev']['runtime'] == 'unverified'


def test_opencode_permissions_and_omp_names_are_distinct(root):
    put(root, 'opencode.jsonc', '''{ // project settings
      "mcp": {"grafit": {"type":"local", "command":["grafit", "mcp"]}},
      "permission": {"grafit_*":"deny"},
      "agent": {"qa": {"permission": {"grafit_search":"allow", "grafit_tests":"ask"}}},
    }''')
    put(root, '.omp/mcp.json', {'mcpServers': {'grafit': {'command': 'grafit-mcp'}}})
    put(root, '.omp/agents/qa.md', '---\ntools: [read, mcp__grafit_tests]\n---\n')
    rows = {r['client']: r['tools'] for r in readiness.role_access(root, role='qa')}
    assert rows['opencode']['grafit_search']['access'] == 'allowed'
    assert rows['opencode']['grafit_tests']['access'] == 'unverified'
    assert rows['opencode']['grafit_review_diff']['access'] == 'denied'
    assert rows['omp']['grafit_tests']['access'] == 'allowed'
    assert rows['omp']['grafit_search']['access'] == 'denied'


def test_explicit_export_is_scoped_redacted_and_expires(root, monkeypatch):
    put(root, '.claude/agents/dev.md', '---\ntools: mcp__grafit__*\n---\n')
    data = dict(client='claude', role='dev', session='session-private', root=str(root), observed_at=time.time(),
                tools=[{'name': 'mcp__grafit__grafit_tests', 'description': 'private data'}],
                denied=['grafit_search'], missing=['grafit_risk'], unsupported=['grafit_dupes'])
    path = put(root, 'inventory.json', data)
    with pytest.raises(ValueError):
        record(root, 'omp', 'dev', 'session-private', path)
    record(root, 'claude', 'dev', 'session-private', path)
    tools = readiness.role_access(root, 'claude', 'dev', 'session-private')[0]['tools']
    assert tools['grafit_tests']['runtime'] == 'verified'
    assert tools['grafit_status']['runtime'] == 'unverified'
    assert tools['grafit_search']['runtime'] == 'denied'
    assert tools['grafit_risk']['runtime'] == 'missing'
    assert tools['grafit_dupes']['runtime'] == 'unsupported'
    assert readiness.role_access(root, 'claude', 'dev', 'other')[0]['runtime'] == 'unverified'
    panel = readiness.role_summary(root)
    assert panel[0]['available'] == 1 and panel[0]['config'] == 'missing'
    assert 'tools' not in panel[0]
    assert 'private' not in json.dumps(panel) + next((common.HOME / 'readiness').glob('*.json')).read_text()
    monkeypatch.setattr(time, 'time', lambda: data['observed_at'] + 3601)
    assert readiness.role_summary(root)[0]['runtime'] == 'unverified'
    with pytest.raises(ValueError):
        record(root, 'claude', 'dev', 'session-private', path)


def test_custom_mcp_commands_are_never_trusted(root):
    put(root, '.mcp.json', {'mcpServers': {'grafit': {'command': 'custom-command', 'args': ['private']}}})
    put(root, '.omp/mcp.json', {'mcpServers': {'grafit': {'disabled': True}}})
    rows = readiness.role_summary(root)
    assert [r['config'] for r in rows] == ['unsupported', 'denied', 'missing']
    assert 'private' not in json.dumps(rows)


def test_stdio_handshake_reports_actual_filtered_catalog_not_session_grants(root):
    env = dict(HOME=str(root), GRAFIT_HOME=str(common.HOME), GRAFIT_MCP_REFRESH='0',
               GRAFIT_USAGE_LOG='0', GRAFIT_TOOLS='status,search', GRAFIT_OFFLINE='1')
    # A checkout's Python files must not be imported by the probe.
    put(root, 'grafit.py', 'raise RuntimeError("wrong module")')
    result = probe(root, candidate('mcp_server'), env, readiness._handshake)
    assert result == {'status': 'verified', 'tools': {'grafit_status', 'grafit_search'}}
    assert not (common.HOME / 'usage.jsonl').exists()
    assert all(r['runtime'] == 'unverified' for r in readiness.role_summary(root))


def test_smoke_missing_native_is_not_success_and_never_uses_production(root, monkeypatch):
    monkeypatch.setenv('GRAFIT_FALKOR_MODULE', str(root / 'missing.so'))
    monkeypatch.setenv('GRAFIT_REDIS_SERVER', str(root / 'missing-server'))
    report = readiness.smoke()
    assert report['ok'] is False and report['error'] == 'native_dependencies_missing'
    assert report['tools']['grafit_review_diff'] == 'unverified'
    assert not common.HOME.exists()


def test_smoke_project_produces_real_reuse_ticket(root, monkeypatch):
    import os
    from grafit import _readiness_smoke as gate, signals

    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    monkeypatch.setenv('HOME', str(root))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    workspace = gate._fixture(root, 'billing', {'HOME': str(root), 'PATH': os.defpath, 'GIT_CONFIG_NOSYSTEM': '1'})
    graph = json.loads((workspace / 'graphify-out/graph.json').read_bytes())
    total = next(n for n in graph['nodes'] if n['id'] == 'calculate_invoice_total')
    signals.observe('billing', 'total', [dict(node_id=total['id'], file=total['source_file'], label=total['label'])])
    module = workspace / 'invoice.py'
    module.write_text(module.read_text().replace('return amount\n', 'return calculate_invoice_total(amount)\n'))
    result = signals.assess('billing', workspace)
    suggestion, = result['reuse']['suggestions']
    assert suggestion['symbol'] == 'calculate_invoice_total'
    assert signals.confirm('billing', suggestion['confirmation_id'], True)['kind'] == 'reuse'
