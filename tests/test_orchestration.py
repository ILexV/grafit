"""Переносимые декларации: граф в памяти и настоящие исходники нескольких проектов."""
import json
from types import SimpleNamespace

import pytest

from grafit import common, orchestration
from .test_routes import Graph


@pytest.fixture
def roots(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'META_PATH', tmp_path / 'meta.json')
    projects = {p: tmp_path / p for p in ('api', 'client')}
    for root in projects.values():
        (root / 'src').mkdir(parents=True)
    return projects


def test_graph_identity_impact_and_simultaneous_work(roots):
    g = Graph()
    g.node('x', 'calculate()', 'src/bill.py')
    g.node('other', 'calculate()', 'src/refund.py')
    g.node('caller', 'checkout()', 'flows/cart.py')
    g.node('sibling', 'save()', 'flows/cart.py')
    g.node('test', 'test_total()', 'tests/cart.py')
    g.edges = [('caller', 'calls', 'x'), ('test', 'calls', 'caller')]
    result = orchestration.analyze({'api': roots['api']}, {'api': g}, [
        {'task': 'fee', 'agent': 'billing', 'project': 'api', 'change': 'signature',
         'symbols': ['src/bill.py:calculate']},
        {'task': 'round', 'agent': 'tax', 'project': 'api', 'symbols': ['@id:x']},
        {'task': 'audit', 'agent': 'qa', 'project': 'api', 'symbols': ['@id:x'], 'change': 'read'},
        {'task': 'cart', 'agent': 'shop', 'project': 'api', 'symbols': ['checkout']},
        {'task': 'save', 'agent': 'shop', 'project': 'api', 'symbols': ['save']},
        {'task': 'unknown', 'agent': 'shop', 'project': 'api', 'symbols': ['calculate']},
    ])
    assert result['shared'][0]['agents'] == ['billing', 'qa', 'tax']
    assert result['tasks'][-1]['unresolved'][0]['reason'] == 'ambiguous'
    assert {(c['kind'], *c['tasks']) for c in result['conflicts']} == {
        ('symbol', 'fee', 'round'), ('file', 'cart', 'save'), ('breaking_dependency', 'cart', 'fee'),
        ('semantic_dependency', 'cart', 'round')}
    assert result['order'].index('round') < result['order'].index('cart')
    assert all(not {'cart', 'save'} <= set(batch) for batch in result['batches'])
    assert {(e['from'], e['to']) for e in result['dependencies']} == {('cart', 'fee'), ('cart', 'round'), ('cart', 'audit')}
    assert result['impact']['fee']['tests'] == [{'file': 'tests/cart.py', 'confidence': 'indirect'}]
    assert result['impact']['fee']['consumers'][0]['source']['label'] == 'checkout()'
    assert next(a for a in result['agents'] if a['agent'] == 'shop')['files'] == 1


def test_workspace_alias_cannot_reuse_another_roots_index(roots):
    graph = Graph()
    graph.node('i', 'render()', 'src/panel.ts')
    common.META_PATH.write_text(json.dumps({'app_ui': {'root': str(roots['client']), 'nodes': 1}}))
    task = {'task': 'view', 'project': 'app-ui', 'agent': 'dev', 'symbols': ['render']}
    local = orchestration.analyze({'app-ui': roots['client']}, {'app-ui': graph}, [task])
    assert local['indexes']['app-ui']['nodes'] == 1
    other = orchestration.analyze({'app-ui': roots['api']}, {'app-ui': graph}, [task])
    assert not other['indexes']['app-ui']['available']
    assert 'panel.ts' not in json.dumps(other)


def test_file_scope_includes_consumers_without_claiming_all_functions(roots):
    class FileGraph(Graph):
        def query(self, q, params):
            if params.keys() == {'sf'}:
                return SimpleNamespace(result_set=[n for n in self.nodes.values() if n[3] == params['sf']])
            return super().query(q, params)

    g = FileGraph()
    g.node('fmt', 'format()', 'src/order.py')
    g.node('use', 'show()', 'src/report.py')
    g.edges = [('use', 'calls', 'fmt')]
    result = orchestration.analyze({'api': roots['api']}, {'api': g}, [
        {'task': 'order', 'agent': 'a', 'project': 'api', 'files': ['src/order.py']},
        {'task': 'fmt', 'agent': 'b', 'project': 'api', 'symbols': ['format']},
        {'task': 'report', 'agent': 'c', 'project': 'api', 'files': ['src/report.py']},
    ])
    assert not result['shared']
    assert result['conflicts'][0]['kind'] == 'file'
    assert result['impact']['order']['symbols'][0]['direct'] == 1
    assert all(result['order'].index(n) < result['order'].index('report') for n in ('order', 'fmt'))
    assert {(d['from'], d['to']) for d in result['dependencies']} == {('report', 'order'), ('report', 'fmt')}


def test_prestart_http_and_existing_diagram_without_index(roots):
    (roots['client'] / 'src/orders.ts').write_text("fetch('/orders/5?token=do-not-export')")
    (roots['api'] / 'src/orders.ts').write_text("router.get('/orders/:id', handle)")
    result = orchestration.analyze(roots, {}, [
        {'task': 'remove', 'agent': 'backend', 'project': 'api', 'files': ['src/orders.ts'], 'change': 'delete'},
        {'task': 'page', 'agent': 'frontend', 'project': 'client', 'files': ['src/orders.ts'], 'depends_on': ['remove']},
    ], architecture={'api': {'.': 'general', 'src': 'rest', 'src/orders.ts': 'ordersRouter'},
                     'client': {'src': 'orderForm'}})
    assert {d['relation'] for d in result['dependencies']} == {'declared', 'http'}
    assert [d['kind'] for d in result['conflicts']] == ['breaking_dependency']
    assert result['impact']['remove']['contracts'][0]['source']['project'] == 'client'
    diagram = result['overlay']
    ids = {n['module']: n['id'] for n in diagram['nodes']}
    assert diagram['edges'] == [{'from': ids['orderForm'], 'to': ids['ordersRouter'], 'relation': 'http'}]
    assert 'ordersRouter' in diagram['mermaid'] and '-->|http|' in diagram['mermaid']
    assert not result['indexes']['client']['available']
    assert 'do-not-export' not in json.dumps(result)
    assert str(roots['client']) not in json.dumps(result)


def test_event_listener_depends_on_publisher_without_a_graph(roots):
    (roots['api'] / 'src/push.ts').write_text("io.emit('order:created', item);")
    (roots['client'] / 'src/events.ts').write_text("socket.on('order:created', render);")
    result = orchestration.analyze(roots, {'api': None}, [
        {'task': 'producer', 'agent': 'a', 'project': 'api', 'files': ['src/push.ts'], 'change': 'rename'},
        {'task': 'listener', 'agent': 'b', 'project': 'client', 'files': ['src/events.ts']},
    ])
    assert [(e['from'], e['to'], e['relation']) for e in result['dependencies']] == [('listener', 'producer', 'ws')]
    assert result['conflicts'][0]['source']['project'] == 'client'
    assert result['conflicts'][0]['target']['project'] == 'api'
    assert all(not row['available'] for row in result['indexes'].values())


def test_unindexed_renamed_implementation_not_same_name_or_secret(roots):
    body = '    total = sum(values)\n    return round(total / max(1, len(values)), 2)\n'
    (roots['api'] / 'src/orders.py').write_text('def average(values):\n' + body)
    (roots['client'] / 'src/cart.py').write_text(
        'def average(values):\n    return sorted(set(values), reverse=True)\n\ndef avg(values):\n' + body)
    tasks = [{'task': 'a', 'project': 'api', 'agent': 'one', 'change': 'add', 'symbols': ['src/orders.py:average']},
             {'task': 'b', 'project': 'client', 'agent': 'two', 'change': 'add', 'files': ['src/cart.py']}]
    result = orchestration.analyze(roots, {}, tasks)
    assert [(d['left']['label'], d['right']['label']) for d in result['duplicates']] == [('average', 'avg')]
    assert 'sum(values)' not in json.dumps(result)
    assert not result['shared']
    (roots['client'] / 'src/link.py').symlink_to(roots['api'] / 'src/orders.py')
    tasks[1]['files'] = ['src/link.py']
    assert not orchestration.analyze(roots, {}, tasks)['duplicates']


def test_planned_conflicts_and_bounded_response(roots):
    tasks = [{'task': name, 'agent': name, 'project': 'api', 'change': 'add',
              'files': ['./src/next.ts'], 'symbols': ['compute']} for name in ['a', 'b', 'c']]
    result = orchestration.analyze(roots, {}, tasks, limit=1)
    assert result['conflicts'][0]['kind'] == 'planned_symbol'
    assert result['truncated'] and len(result['conflicts']) == 1
    assert all(a['conflicts'] == 2 for a in result['agents'])


def test_shared_graph_state_requires_a_write_and_keeps_reads_parallel(roots):
    graph = Graph()
    for name in ('load', 'view', 'save', 'state'):
        graph.node(name, name, name + '.ts')
    graph.edges = [('load', 'reads_state', 'state'), ('view', 'reads_state', 'state'),
                   ('save', 'writes_state', 'state')]
    result = orchestration.analyze({'api': roots['api']}, {'api': graph}, [
        {'task': name, 'project': 'api', 'agent': name, 'symbols': [name]} for name in ('load', 'view', 'save')
    ])
    assert result['batches'] == [['load', 'view'], ['save']]
    assert {tuple(c['tasks']) for c in result['conflicts'] if c['kind'] == 'shared_resource'} == {
        ('load', 'save'), ('save', 'view')}


def test_order_uses_full_unpaginated_graph_and_reports_only_actual_cycles(roots):
    tasks = [{'task': name, 'agent': name, 'project': 'api', 'contracts': ['GET /orders/{id}'],
              'depends_on': depends} for name, depends in (
                  ('after', ['next']), ('next', ['start']), ('start', []), ('a', ['b']),
                  ('b', ['a']), ('waiting', ['a']), ('parallel', []))]
    result = orchestration.analyze(roots, {}, tasks, limit=1)
    assert result['truncated']
    assert result['cycles'] == [['a', 'b']]
    assert result['blocked'] == ['a', 'b', 'waiting']
    assert result['batches'] == [['start'], ['next'], ['after'], ['parallel']]
    assert result['conflicts'][0]['kind'] == 'contract'


@pytest.mark.parametrize('override', [{'files': ['../other.py']}, {'files': ['/etc/passwd']},
                                      {'symbols': ['.env:SECRET']}, {'files': ['src/private-key.ts']},
                                      {'project': 'outside'}, {'depends_on': ['unrelated']}, {'change': 'run'}])
def test_invalid_declarations_are_rejected_before_analysis(roots, override):
    with pytest.raises(ValueError):
        orchestration.analyze(roots, {}, [{'task': 'x', 'agent': 'a', 'project': 'client',
                                           'files': ['x.py'], **override}])
