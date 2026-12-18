"""Реальные SQLite, рабочие каталоги и события; без сервера и пользовательских данных."""
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pytest

from grafit import common, coordination
from .test_routes import Graph


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    roots = {name: tmp_path / name for name in ('api', 'front')}
    for root in roots.values():
        root.mkdir()
    monkeypatch.setattr(common, 'REGISTRY_PATH', tmp_path / 'projects.json')
    monkeypatch.setattr(common, 'META_PATH', tmp_path / 'meta.json')
    return tmp_path / 'state' / 'tasks.sqlite', roots


def task(name, **fields):
    return {'id': name, 'project': 'api', 'agent': 'agent-' + name, 'files': ['lib.py'], **fields}


def test_durable_advisory_claims_expiry_and_cursor(workspace, monkeypatch):
    clock = [1000]
    monkeypatch.setattr(coordination, 'time', SimpleNamespace(time=lambda: clock[0]))
    reg = coordination.Registry(*workspace)
    claims = {'files': ['./lib.py'], 'symbols': ['parse'], 'contracts': ['GET /order/{id}']}
    reg.upsert(task('a', ttl=10, **claims))
    reg.upsert(task('b', **claims))
    reg.upsert(task('other', project='front', **claims))
    reg.upsert(task('read', change='read', **claims))
    reopened = coordination.Registry(*workspace)
    snap = reopened.snapshot()
    assert {c['kind'] for c in snap['conflicts']} == {'planned_symbol', 'contract'}
    assert all(c['tasks'] == ['a', 'b'] for c in snap['conflicts'])
    assert {(r['kind'], r['target']) for r in snap['reservations'] if r['tasks'] == ['a', 'b'] and r['advisory']} == {
        ('file', 'lib.py'), ('symbol', 'parse'), ('contract', 'GET /order/{id}')}
    assert all(not {'a', 'b'} <= set(batch) for batch in snap['batches'])
    clock[0] += 9
    reopened.upsert(task('a', files=['new.py'], ttl=10))
    cursor = reopened.events()[-1]['id']
    clock[0] += 1
    assert reg.events(cursor) == []
    assert not reg.snapshot()['conflicts']
    clock[0] += 9
    assert [(e['task_id'], e['type']) for e in reg.events(cursor)] == [('a', 'task_expired')]
    assert not reopened.remove('a')['removed']
    assert all('a' not in r['tasks'] for r in reopened.snapshot()['reservations'])
    assert reopened.remove('b')['removed']
    assert reg.events(cursor)[-1]['type'] == 'task_removed'


def test_graph_scope_semantic_dependency_order_and_stale_notifications(workspace):
    path, roots = workspace
    lib = roots['api'] / 'lib.py'
    lib.write_text('private source in working copy')
    graph = Graph()
    graph.node('use', 'render()', 'page.py')
    graph.node('calc', 'calculate()', 'lib.py')
    graph.node('sibling', 'sibling()', 'lib.py')
    graph.node('hidden', 'sensitive graph fragment', '.env')
    graph.edges = [('use', 'calls_ts', 'calc'), ('use', 'calls', 'hidden')]
    reg = coordination.Registry(*workspace, graphs={'api': graph})
    reg.upsert(task('client', files=[], symbols=['render'], description='description for task only'))
    reg.upsert(task('provider', files=[], symbols=['lib.py:calculate']))
    reg.upsert(task('unrelated', files=[], symbols=['sibling']))
    snap = reg.snapshot()
    assert [(d['from'], d['to'], d['relation']) for d in snap['dependencies']] == [('client', 'provider', 'calls_ts')]
    assert snap['order'].index('provider') < snap['order'].index('client')
    assert any(c['kind'] == 'semantic_dependency' and c['tasks'] == ['client', 'provider'] for c in snap['conflicts'])
    cursor = reg.events()[-1]['id']
    lib.write_text('updated private source')
    # Восстановление без подключения к графу не теряет подписку и исходную отметку.
    other = coordination.Registry(*workspace)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: other.poll(), range(8)))
    client = [e for e in reg.events(cursor) if e['task_id'] == 'client']
    assert [(e['type'], e['files']) for e in client] == [('dependency_changed', ['lib.py']), ('context_stale', ['lib.py'])]
    assert all(t['stale'] for t in other.snapshot()['tasks'])
    assert 'description for task only' not in json.dumps(reg.events())
    for value in ('sensitive graph fragment', '.env', 'private source', str(roots['api'])):
        assert value not in json.dumps(snap)
        assert value.encode() not in path.read_bytes()


def test_disjoint_mutations_of_same_graph_resource_are_serialized(workspace):
    graph = Graph()
    for name in ('a', 'b', 'c', 'orders'):
        graph.node(name, name, name + '.ts')
    graph.edges = [('a', 'reads_table', 'orders'), ('a', 'writes_table', 'orders'),
                   ('b', 'reads_table', 'orders'), ('c', 'reads_table', 'orders')]
    reg = coordination.Registry(*workspace, graphs={'api': graph})
    for name in ('a', 'b', 'c'):
        reg.upsert(task(name, files=[name + '.ts']))
    snap = reg.snapshot()
    assert {tuple(c['tasks']) for c in snap['conflicts'] if c['kind'] == 'shared_resource'} == {('a', 'b'), ('a', 'c')}
    assert snap['batches'] == [['a'], ['b', 'c']]


def test_offline_graph_import_and_explicit_context_rebase(workspace):
    path, roots = workspace
    api = roots['api']
    (api / 'lib.py').write_text('def calculate(): return 1')
    (api / 'page.py').write_text('from lib import calculate\nprint(calculate())')
    reg = coordination.Registry(*workspace)
    declaration = task('caller', files=['page.py'], context=['doc.txt'])
    reg.upsert(declaration)
    reg.upsert(task('lib'))
    assert reg.snapshot()['order'] == ['lib', 'caller']
    (api / 'lib.py').unlink()
    reg.poll()
    assert any(e['type'] == 'dependency_changed' and e['task_id'] == 'caller' for e in reg.events())
    reg.upsert(declaration)
    assert not reg.snapshot()['tasks'][0]['stale']
    cursor = reg.events()[-1]['id']
    (api / 'doc.txt').write_text('source that must not appear')
    reg.poll()
    assert [(e['type'], e['files']) for e in reg.events(cursor)] == [('context_stale', ['doc.txt'])]
    assert b'source that must not appear' not in path.read_bytes()


def test_explicit_provider_and_cycle_handling(workspace):
    _, roots = workspace
    reg = coordination.Registry(*workspace)
    reg.upsert(task('a', depends_on=['z']))
    assert reg.snapshot()['blocked'] == ['a']
    reg.upsert(task('z', project='front', files=['ui.js']))
    assert reg.snapshot()['order'] == ['z', 'a']
    cursor = reg.events()[-1]['id']
    (roots['front'] / 'ui.js').write_text('let value = 4;')
    reg.poll()
    assert any(e['type'] == 'dependency_changed' and e['dependencies'] == ['z'] for e in reg.events(cursor))
    reg.upsert(task('z', project='front', files=['ui.js'], depends_on=['a']))
    assert reg.snapshot()['cycles'] == [['a', 'z']]
    assert reg.snapshot()['order'] == []
    reg.remove('z')
    assert reg.snapshot()['missing'] == ['z']


def test_parallel_registrations_and_workspace_rebinding(workspace):
    path, roots = workspace
    reg = coordination.Registry(*workspace)
    names = [f'worker{i}' for i in range(12)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda n: coordination.Registry(*workspace).upsert(task(n, files=[n + '.py'])), names))
    assert {t['id'] for t in reg.snapshot()['tasks']} == set(names)
    assert len({e['id'] for e in reg.events()}) == len(names)
    with pytest.raises(ValueError):
        reg.upsert(task('worker1', project='front'))
    rebound = coordination.Registry(path, {'api': roots['front']})
    assert not rebound.snapshot()['tasks'] and not rebound.events()
    rebound.upsert(task('worker1', files=['new.py']))
    assert not any('new.py' in t['files'] for t in reg.snapshot()['tasks'])


@pytest.mark.parametrize('override', [{'project': 'outside'}, {'files': ['../outside']}, {'files': ['.env']},
                                     {'context': ['linked.py']}, {'files': ['linked.py']}, {'ttl': 0},
                                     {'ttl': True}, {'ttl': float('nan')}, {'contracts': ['GET /a?key=value']},
                                     {'symbols': ['.env:VAR']}, {'depends_on': ['a']}])
def test_rejected_tasks_do_not_generate_events(workspace, override):
    _, roots = workspace
    (roots['api'] / 'linked.py').symlink_to(roots['front'] / 'source.py')
    reg = coordination.Registry(*workspace)
    with pytest.raises(ValueError):
        reg.upsert(task('a', **override))
    assert reg.events() == []
