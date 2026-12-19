"""Lifecycle tests use a private home, no package manager, Docker or running database."""
import argparse
import json
import zipfile

import pytest

from grafit import _archives, _lifecycle, _mcp_runtime, common, installer, maintenance, sources


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / 'grafit'
    path.mkdir()
    monkeypatch.setattr(common, 'HOME', path)
    for attr, file in (('CONFIG_PATH', 'config.json'), ('REGISTRY_PATH', 'projects.json'),
                       ('META_PATH', 'meta.json')):
        monkeypatch.setattr(common, attr, path / file)
    monkeypatch.delenv('GRAFIT_EMBED_URL', raising=False)
    monkeypatch.delenv('GRAFIT_OFFLINE', raising=False)
    monkeypatch.delenv('DOCKER_HOST', raising=False)
    monkeypatch.chdir(tmp_path)
    return path


def run(*words):
    parser = argparse.ArgumentParser()
    parser.set_defaults(host='localhost', port=6399)
    maintenance.register(parser.add_subparsers())
    args = parser.parse_args(list(map(str, words)))
    args.fn(args)


def project(home):
    root = home.parent / 'repo'
    root.mkdir()
    common.save_registry({'demo': str(root)})
    common.save_config({'model': 'demo-e5', 'dim': 2, 'is_e5': True, 'custom': {'x': 6}})
    common.save_meta('demo', model='demo-e5', dim=2, root=str(root), nodes=1, edges=0,
                     no_snippets=True, index_version=sources.INDEX_VERSION - 1)
    return root


def test_repair_malformed_state_recovers_from_metadata_without_touching_db(home):
    root = project(home)
    common.CONFIG_PATH.write_bytes(b'{broken')
    common.REGISTRY_PATH.write_bytes(b'not json')
    run('repair', '--config-only')
    assert common.CONFIG_PATH.read_bytes() == b'{broken'
    assert common.REGISTRY_PATH.read_bytes() == b'not json'
    run('repair', '--config-only', '--apply')
    assert common.load_config() == {'model': 'demo-e5', 'dim': 2, 'is_e5': True}
    assert common.load_registry() == {'demo': str(root)}
    assert next(home.glob('recovery-*/config.json')).read_bytes() == b'{broken'
    assert next(home.glob('recovery-*/projects.json')).read_bytes() == b'not json'


def test_repair_keeps_custom_settings_and_never_follows_links(home):
    project(home)
    common.update_config(dim=-1, embed_url='file:///private')
    run('repair', '--config-only', '--apply')
    assert common.load_config() == {'model': 'demo-e5', 'dim': 2, 'is_e5': True, 'custom': {'x': 6}}
    outside = home.parent / 'user-data'
    common.CONFIG_PATH.rename(outside)
    common.CONFIG_PATH.symlink_to(outside)
    with pytest.raises(SystemExit, match='обычный файл'):
        run('repair', '--config-only', '--apply')
    assert common.CONFIG_PATH.is_symlink() and json.loads(outside.read_bytes())['custom'] == {'x': 6}


def test_archive_roundtrip_and_reject_unknown_entries_before_writes(home, tmp_path):
    root = project(home)
    path = tmp_path / 'project.zip'
    manifest = sources.manifest_path('demo')
    common.atomic_json(manifest, {'sha': 'ab', 'files': {}, 'dirty': []})
    run('backup', path, '--config-only')
    assert path.stat().st_mode & 0o077 == 0
    with pytest.raises(SystemExit, match='новое имя'):
        run('backup', path, '--config-only')
    manifest.unlink()
    common.update_config(custom={'x': 10})
    run('restore', path)
    assert common.load_config()['custom'] == {'x': 10} and not manifest.exists()
    run('restore', path, '--apply')
    assert common.load_config()['custom'] == {'x': 6}
    assert common.load_registry()['demo'] == str(root)
    assert json.loads(manifest.read_bytes())['sha'] == 'ab'
    with zipfile.ZipFile(path, 'a') as z:
        z.writestr('../user-data', 'unexpected')
    common.update_config(custom={'x': 12})
    with pytest.raises(SystemExit, match='состав архива'):
        run('restore', path, '--apply')
    assert common.load_config()['custom'] == {'x': 12}
    assert not (tmp_path / 'user-data').exists()


def test_restore_refuses_to_reassign_an_existing_graph(home, tmp_path):
    project(home)
    path = tmp_path / 'project.zip'
    run('backup', path, '--config-only')
    common.save_registry({'demo': str(tmp_path / 'other')})
    with pytest.raises(SystemExit, match='другой проект'):
        run('restore', path, '--apply')
    assert common.load_registry()['demo'] == str(tmp_path / 'other')


def test_publication_failure_restores_preexisting_files(home, monkeypatch):
    project(home)
    old = common.CONFIG_PATH.read_bytes()
    write = common.atomic_json

    def disk_full(path, data, **kwargs):
        if path == common.REGISTRY_PATH:
            raise OSError('disk full')
        write(path, data, **kwargs)

    monkeypatch.setattr(common, 'atomic_json', disk_full)
    with pytest.raises(OSError, match='disk full'):
        _archives.publish({common.CONFIG_PATH: {'x': 1}, common.REGISTRY_PATH: {}})
    assert common.CONFIG_PATH.read_bytes() == old


@pytest.mark.parametrize("versioned", [False, True])
def test_old_index_migration_rebuilds_only_outdated_graphs(home, monkeypatch, versioned):
    from grafit import cli, refresh, index
    root = project(home)
    if versioned:
        common.update_config(fastembed=cli.PINNED_FASTEMBED)
    (root / 'graphify-out').mkdir()
    graph = root / 'graphify-out/graph.json'
    graph.write_text('{}')
    class DB:
        def execute_command(self, cmd):
            return [b'demo']
    db = DB()
    db.connection = db
    monkeypatch.setattr(common, 'connect', lambda *args: db)
    calls = []

    def reload_graph(**kw):
        calls.append(kw)
        common.save_meta('demo', index_version=sources.INDEX_VERSION)

    monkeypatch.setattr(index, 'index_project', reload_graph)
    monkeypatch.setattr(refresh, 'graphify_update', lambda *a, **kw: True)
    run('migrate')
    assert not calls
    run('migrate', '--apply')
    run('migrate', '--apply')
    assert len(calls) == 1
    assert calls[0]['graph'] == 'demo' and calls[0]['no_snippets']
    assert calls[0]['no_cache'] is not versioned
    common.save_meta('demo', index_version=sources.INDEX_VERSION + 1)
    with pytest.raises(SystemExit, match='более новой'):
        run('migrate', '--apply')
    assert len(calls) == 1


def test_real_graph_archive_carries_vectors_and_discards_failed_stage(home, tmp_path, monkeypatch):
    from grafit import index
    project(home)
    original = ['n', 'label', 'code', 'lib.py', 'L1', None, '', 'snippet', 'hash', '', [0.5, -1.0]]
    path = tmp_path / 'full.zip'
    seen = []

    class Graph:
        def ro_query(self, query):
            rows = [original] if 'n.embedding' in query and 'SKIP 0' in query else []
            return argparse.Namespace(result_set=rows)

        def select_graph(self, name):
            return self

        def execute_command(self, command):
            return ['demo']

        def delete(self, *keys):
            seen.extend(keys)

    db = Graph()
    db.connection = db
    monkeypatch.setattr(common, 'connect', lambda *a: db)
    run('backup', path)
    common.update_config(custom={'x': 99})

    def bad_count(db, stage, rows, links, dim, vectors, revision):
        assert stage != 'demo' and rows[0]['text'] == 'snippet'
        assert list(vectors[0]) == [0.5, -1.0] and dim == 2
        return 0, 0, revision

    monkeypatch.setattr(index, '_build_graph', bad_count)
    with pytest.raises(SystemExit, match='не полностью'):
        run('restore', path, '--apply')
    assert seen and all(name.startswith('grafit_restore_') for name in seen)
    assert common.load_config()['custom']['x'] == 99


def test_doctor_continues_after_service_errors_without_leaking_settings(home, monkeypatch, capsys):
    root = project(home)
    (root / '.mcp.json').write_text('{invalid')
    common.update_config(embed_url='http://127.0.0.1:6401', private='never-print')
    monkeypatch.setattr(_mcp_runtime.psutil, 'process_iter', lambda: iter(()))
    monkeypatch.setattr(_lifecycle, 'containers', lambda: {})
    monkeypatch.setattr(common, '_probe_embed', lambda *a: {'model': 'wrong', 'status': 'ok'})

    def unavailable(*args):
        raise OSError('never-print')

    monkeypatch.setattr(common, 'connect', unavailable)
    with pytest.raises(SystemExit) as error:
        run('doctor', '--json')
    assert error.value.code == 1
    text = capsys.readouterr().out
    assert 'never-print' not in text
    errors = {c['component'] for c in json.loads(text)['checks'] if c['status'] == 'error'}
    assert {'graphs', 'model', 'mcp:repo:claude'} <= errors


def test_doctor_warns_about_live_older_mcp_without_failing(home, monkeypatch, capsys):
    from grafit import cli, native
    common.save_config({'model': 'demo-e5', 'dim': 2, 'is_e5': True, 'embed_url': 'http://127.0.0.1:6401'})
    monkeypatch.setattr(_lifecycle, 'containers', lambda: {})
    monkeypatch.setattr(native, 'status', lambda: {})
    monkeypatch.setattr(common, '_probe_embed', lambda url: {'status': 'ok', 'dim': 2, 'model': 'demo-e5',
                                                            'fastembed': cli.PINNED_FASTEMBED})
    monkeypatch.setattr(maintenance.metadata, 'version', lambda package: cli.PINNED_FASTEMBED)
    monkeypatch.setattr(common, 'connect', lambda *args: None)
    monkeypatch.setattr(_archives, 'live_graphs', lambda db: set())
    proc = _mcp_runtime.psutil.Process()
    monkeypatch.setattr(_mcp_runtime.psutil, 'process_iter', lambda: iter([proc]))
    monkeypatch.setattr(_mcp_runtime, '__version__', '0.0.1')
    with _mcp_runtime.registered():
        run('doctor', '--json')
        data = json.loads(capsys.readouterr().out)
        check, = (c for c in data['checks'] if c['component'] == 'mcp-runtime')
        assert data['ok'] and check['status'] == 'warning'
        assert '0.0.1' in check['message'] and f'PID {proc.pid}' in check['message']
        run('doctor')
        assert check['message'] in capsys.readouterr().out


def test_update_instructions_previews_and_preserves_manual_rules_without_an_index(home, tmp_path, monkeypatch, capsys):
    root = tmp_path / 'repo'
    root.mkdir()
    path = root / 'AGENTS.md'
    path.write_text('My rules\n')
    installer.configure(root, 'omp', apply=True)
    old = path.read_text()
    monkeypatch.setattr(installer, '__version__', '9.9.9')
    _lifecycle._instructions(False)
    assert '9.9.9' in capsys.readouterr().out and path.read_text() == old
    _lifecycle._instructions(True)
    assert '9.9.9' in path.read_text() and 'My rules' in path.read_text()


def test_container_update_rolls_back_original_service_on_health_failure(home, monkeypatch):
    commands = []
    monkeypatch.setattr(_lifecycle, '_docker', lambda *cmd, **kw: commands.append(cmd))
    monkeypatch.setattr(_lifecycle, 'containers', lambda: {'grafit-embed': {'id': 'new', 'owned': True}})
    original = {'id': 'old', 'running': True}

    def start():
        commands.append(('create', 'new'))

    def invalid():
        raise RuntimeError('incompatible model')

    with pytest.raises(RuntimeError, match='incompatible model'):
        _lifecycle._replace('grafit-embed', original, start, invalid, 1)
    assert commands[-3:] == [('rm', '-f', 'new'), ('rename', 'old', 'grafit-embed'), ('start', 'old')]
    assert ('rm', 'old') not in commands


def test_docker_only_update_does_not_recreate_custom_service(home, monkeypatch):
    project(home)
    calls = []
    monkeypatch.setattr(_lifecycle, 'containers', lambda: {'grafit-embed': {'owned': False}})
    monkeypatch.setattr(_lifecycle, '_docker', lambda *cmd, **kw: calls.append(cmd))
    monkeypatch.setattr(_lifecycle.metadata, 'version', lambda pkg: '0.8.0')
    with pytest.raises(SystemExit, match='сторонняя конфигурация'):
        run('update', '--containers-only', '--apply')
    assert not calls and common.load_config()['custom'] == {'x': 6}


def test_uninstall_preserves_data_by_default_and_ignores_unrelated_files(home, monkeypatch):
    project(home)
    unrelated = home / 'my-own-file'
    unrelated.write_text('keep')
    monkeypatch.setattr(_lifecycle, 'containers', lambda: {})
    calls = []
    monkeypatch.setattr(_lifecycle, '_package_command', lambda remove: ['uv', 'tool', 'uninstall', 'grafit-mcp'])
    monkeypatch.setattr(_lifecycle.subprocess, 'run', lambda cmd, **kwargs: calls.append(cmd))
    monkeypatch.setattr(_lifecycle.shutil, 'which', lambda *args: None)
    run('uninstall', '--purge')
    assert common.CONFIG_PATH.exists() and not calls
    run('uninstall', '--apply')
    assert calls == [['uv', 'tool', 'uninstall', 'grafit-mcp']]
    assert common.load_registry()['demo'] and common.CONFIG_PATH.exists()
    run('uninstall', '--purge', '--apply')
    assert not common.CONFIG_PATH.exists() and not common.REGISTRY_PATH.exists()
    assert unrelated.read_text() == 'keep'
