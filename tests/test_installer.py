import argparse
import json
import os
import socket
import sys

import pytest
import tomlkit

from grafit import cli, common, installer, native, offline


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / 'state'
    monkeypatch.setattr(common, 'HOME', home)
    monkeypatch.setattr(common, 'CONFIG_PATH', home / 'config.json')
    monkeypatch.delenv('GRAFIT_OFFLINE', raising=False)
    root = tmp_path / 'demo'
    root.mkdir()
    return root


@pytest.mark.parametrize('client,file,section', [
    ('claude', '.mcp.json', 'mcpServers'), ('omp', '.omp/mcp.json', 'mcpServers'),
    ('opencode', 'opencode.json', 'mcp'), ('codex', '.codex/config.toml', 'mcp_servers')])
def test_setup_preserves_siblings_and_previews_only_owned_settings(project, client, file, section):
    path = project / file
    path.parent.mkdir(exist_ok=True)
    parse = tomlkit.parse if client == 'codex' else json.loads
    sibling = {'command': 'other', 'env': {'SAMPLE': 'do-not-display'}}
    data = {section: {'existing': sibling}, 'notes': 'untouched'}
    original = ('# retain\n' + tomlkit.dumps(data) if client == 'codex' else json.dumps(data))
    path.write_text(original)
    preview = installer.configure(project, client)
    assert 'do-not-display' not in preview['preview']
    assert path.read_text() == original and not common.HOME.exists()
    installer.configure(project, client, apply=True)
    updated = parse(path.read_text())
    assert updated[section]['existing'] == sibling
    entry = updated[section]['grafit']
    if client == 'opencode':
        assert entry['type'] == 'local' and entry['command'] == ['grafit', 'mcp']
    else:
        assert entry['command'] == 'grafit' and entry['args'] == ['mcp']
    assert not installer.configure(project, client)['changed']
    assert installer.installed_roots() == [project]
    installer.unconfigure(project, client, apply=True)
    assert parse(path.read_text()) == data
    if client == 'codex':
        assert '# retain' in path.read_text()


def test_jsonc_comments_and_quoted_decoy_key_survive(project):
    path = project / 'opencode.jsonc'
    path.write_text('{\n// "mcp": {}\n"other":{"mcp":{}}, "mcp": { /* keep */ "one": {"url":"https://example"}, },\n}')
    installer.configure(project, 'opencode', apply=True)
    text = path.read_text()
    assert '/* keep */' in text and text.count('"grafit":') == 1
    assert '"other":{"mcp":{}}' in text
    assert 'https://example' in text and not installer.configure(project, 'opencode')['changed']
    installer.unconfigure(project, 'opencode', apply=True)
    assert '"grafit"' not in path.read_text() and '/* keep */' in path.read_text()


def test_stack_change_updates_managed_rules_not_private_user_text(project):
    rules = project / 'AGENTS.md'
    rules.write_bytes(b'private header\r\n')
    installer.configure(project, 'codex', apply=True)
    installer.configure(project, 'omp', apply=True)
    (project / 'frontend').mkdir()
    (project / 'frontend/app.tsx').touch()
    (project / 'backend.csproj').touch()
    before = rules.read_bytes() + b'private footer\r\n'
    rules.write_bytes(before)
    plan = installer.update_instructions(project)
    assert rules.read_bytes() == before and 'private' not in plan['preview']
    assert 'React' in plan['preview'] and '.NET' in plan['preview']
    installer.update_instructions(project, apply=True)
    current = rules.read_bytes()
    assert current.startswith(b'private header\r\n') and current.endswith(b'private footer\r\n')
    assert b'calls_ts' in current and b'calls_roslyn' in current
    installer.unconfigure(project, 'omp', apply=True)
    assert rules.read_bytes() == current
    installer.unconfigure(project, 'codex', apply=True)
    assert rules.read_bytes() == b'private header\r\nprivate footer\r\n'


def test_manual_edits_preserved_on_update_and_uninstall(project):
    installer.configure(project, 'claude', apply=True)
    path = project / '.mcp.json'
    custom = {'mcpServers': {'grafit': {'command': 'private-wrapper'}}}
    path.write_text(json.dumps(custom))
    rules = project / 'CLAUDE.md'
    edited = rules.read_text().replace('grafit_search', 'private note')
    rules.write_text(edited)
    (project / 'go.mod').touch()
    result = installer.update_instructions(project, apply=True)
    assert result['conflicts'] and 'private note' not in result['preview']
    result = installer.unconfigure(project, 'claude', apply=True)
    assert result['conflicts'] and 'private-wrapper' not in result['preview']
    assert rules.read_text() == edited and json.loads(path.read_text()) == custom


def test_uninstall_does_not_remove_preexisting_identical_config(project):
    path = project / '.mcp.json'
    original = '{"mcpServers":{"grafit":{"command":"grafit","args":["mcp"]}}}'
    path.write_text(original)
    installer.configure(project, 'claude', apply=True)
    installer.unconfigure(project, 'claude', apply=True)
    assert path.read_text() == original


def test_symlink_and_malformed_settings_prevent_partial_update(project):
    outside = project.parent / 'other'
    outside.write_text('private')
    (project / 'AGENTS.md').symlink_to(outside)
    with pytest.raises(ValueError):
        installer.configure(project, 'omp', apply=True)
    assert outside.read_text() == 'private' and not (project / '.omp').exists()
    path = project / '.mcp.json'
    path.write_text('{"mcpServers":{},"mcpServers":{}}')
    with pytest.raises(ValueError):
        installer.configure(project, 'claude', apply=True)
    assert not (project / 'CLAUDE.md').exists()


def test_interactive_cancel_and_cli_confirm(project, monkeypatch):
    from grafit import hardware
    monkeypatch.setattr(hardware, 'detect', lambda: {'cpu_count': 1, 'gpu': 'cpu'})
    answers = iter(['omp', 'existing', 'n', 'y', 'n'])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    monkeypatch.setattr(sys, 'argv', ['grafit', 'setup', str(project)])
    cli.main()
    assert not list(project.iterdir())
    monkeypatch.setattr(sys, 'argv', ['grafit', 'init', str(project), '--client', 'omp', '--no-index', '--apply'])
    cli.main()
    assert (project / 'AGENTS.md').exists() and (project / '.omp/mcp.json').exists()


def test_offline_does_not_use_remote_endpoints_or_download_missing_models(project, monkeypatch):
    monkeypatch.setenv('GRAFIT_OFFLINE', '1')
    monkeypatch.setenv('GRAFIT_EMBED_URL', 'https://example.invalid:444')
    assert common.embed_url() is None
    with pytest.raises(ValueError):
        common.connect('example.invalid', 6379)
    with pytest.raises(ValueError):
        common.emb_redis('example.invalid', 6379)
    with pytest.raises(ValueError):
        offline.prepare('unavailable')
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **kw: pytest.fail('unexpected DNS lookup'))
    with pytest.raises(ValueError, match='Could not load model'):
        common.make_embedder('BAAI/bge-small-en-v1.5')


def test_offline_enable_rejects_unprepared_cache(project):
    with pytest.raises(ValueError, match='prepare'):
        offline.enable()
    assert not offline.enabled()


def test_native_stop_ignores_reused_pid(project):
    pytest.importorskip('psutil')
    common.atomic_json(common.HOME / 'native/db.json', {'pid': os.getpid(), 'created': 0})
    assert native.stop()['db']['running'] is False
    assert not (common.HOME / 'native/db.json').exists()


def test_native_db_persists_across_owned_restarts(project, monkeypatch):
    pytest.importorskip('redislite')
    import redis
    monkeypatch.delenv('GRAFIT_REDIS_SERVER', raising=False)
    monkeypatch.delenv('GRAFIT_FALKOR_MODULE', raising=False)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    args = argparse.Namespace(no_embed=True, port=port)
    try:
        started = native.start(args)
        assert started['db']['running'] and not started['embed']['running']
        assert native.start(args)['db']['pid'] == started['db']['pid']
        with redis.Redis(host='127.0.0.1', port=port) as client:
            client.execute_command('GRAPH.QUERY', 'sample', 'CREATE (:Demo)')
        assert not native.stop()['db']['running']
        native.start(args)
        with redis.Redis(host='127.0.0.1', port=port) as client:
            assert b'sample' in client.execute_command('GRAPH.LIST')
    finally:
        native.stop()
