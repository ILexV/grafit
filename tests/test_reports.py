import asyncio
import json
from contextvars import copy_context

import pytest

from grafit import common, eval, mcp_server as m, reports
from tests.fakes import FakeGraph


def test_layer_boundaries(tmp_path):
    assert common.kind_matches('server/src/office-wait.ts', 'code', 'backend')
    assert not common.kind_matches('server/src/ssh-exec.ts', 'code', 'frontend')
    assert common.layer_of('client/src/api/client.ts') == 'frontend'
    assert common.layer_of('services/api/v1.ts') == 'backend'
    for package, pkg in [('billing', {'dependencies': {'fastify': '^4'}}),
                         ('shop', {'grafit': {'layer': 'frontend'}, 'dependencies': {'express': '*'}})]:
        folder = tmp_path / 'packages' / package
        folder.mkdir(parents=True)
        (folder / 'package.json').write_text(json.dumps(pkg))
    nodes = [{'source_file': f'packages/{p}/src/index.ts'} for p in ('billing', 'shop')]
    def classify():
        common.configure_layers(tmp_path, nodes)
        return [common.layer_of(n['source_file']) for n in nodes]
    assert copy_context().run(classify) == ['backend', 'frontend']


def test_no_snippets_outside_workspace(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    outside = tmp_path / 'outside.ts'
    outside.write_text('private')
    (root / 'link.ts').symlink_to(outside)
    for sf in ['../outside.ts', 'link.ts', str(outside), 'server/data/key.ts', '.env.local']:
        assert not common.source_path(root, sf)
        assert not common.read_snippet(root, sf, 'L1')


@pytest.fixture
def projects(tmp_path, monkeypatch):
    graphs = {name: FakeGraph([(f'{name}{i}', f'Zoom{i}()', 'code', f'{name}/f{i}.ts', 'L1', 0.1 + i / 100)
                              for i in range(3)]) for name in ('a', 'b')}
    monkeypatch.setattr(m, '_graph', lambda p: (graphs[p or 'a'], p or 'a'))
    monkeypatch.setattr(m, '_root', lambda name: str(tmp_path))
    monkeypatch.setattr(m, '_embed', lambda q: ([0.0], {}))
    monkeypatch.setattr(m.common, 'graph_freshness', lambda *a: {'state': 'unknown'})
    monkeypatch.setattr(m, 'USAGE_LOG', tmp_path / 'usage.jsonl')
    return graphs


def test_combined_page_is_stable_and_scoped(projects):
    def ids(k, offset=0):
        result = json.loads(m.grafit_search('zoom', projects=['a', 'b', 'b'], k=k, output='json', offset=offset))
        return [i['node_id'] for i in result['items']]
    both = ids(6)
    assert set(both) == {'a0', 'a1', 'a2', 'b0', 'b1', 'b2'}
    assert ids(2) + ids(2, 2) + ids(2, 4) == both
    assert 'b/f0' not in m.grafit_search('zoom', project='a', output='compact')
    with pytest.raises(ValueError):
        m.grafit_search('zoom', project='a', projects=['b'])


def test_mcp_batch_rejects_recursion_and_survives_invalid_input(projects):
    calls = [{'tool': 'batch'}, {'tool': 'feedback'}, {'tool': 'search', 'arguments': {'k': 'oops'}},
             {'tool': 'search', 'arguments': {'question': 'zoom', 'output': 'json', 'project': 'b'}}]
    result = asyncio.run(m.mcp.call_tool('grafit_batch', {'calls': calls}))
    content = result[0] if isinstance(result, tuple) else result
    rows = json.loads(content[0].text)['results']
    assert all(row.get('error') for row in rows[:3])
    assert rows[3]['result']['items'][0]['project'] == 'b'


def test_patterns_require_distinct_files(monkeypatch):
    rows = [{'file': f'app/{f}.ts', 'node_id': i, 'location': 'L1', 'label': f'fn{i}()'}
            for i, f in enumerate(('a', 'b', 'a'))]
    monkeypatch.setattr(m.search, 'neighbors', lambda g, n, k: [
        ('out', 'calls_ts', 'authorize()', 'lib/auth.ts'),
        ('out', 'calls', 'onlyOnce()', 'lib/x.ts')] if n != 1 else [('out', 'calls', 'authorize()', 'lib/auth.ts')])
    patterns = reports.patterns(None, rows, 5)
    assert [p['value'] for p in patterns if p['relation'] == 'calls'] == ['authorize()']


def test_context_preserves_json_budget_and_related_evidence(projects, monkeypatch):
    monkeypatch.setattr(m.insights, 'risk', lambda g, s: {'level': 'high', 'tests': [{'sf': 'zoom.test.ts'}]})
    monkeypatch.setattr(m.contracts, 'links', lambda roots: [{'contract': 'GET /zoom',
                        'source': {'project': 'a', 'file': 'a/f0.ts'}, 'target': {'project': 'a', 'file': 'api.ts'}}])
    item = json.loads(m.grafit_context('зум', k=1))['items'][0]
    assert item['tests'] == ['zoom.test.ts'] and item['contracts'] == ['GET /zoom']
    for size in (128, 200, 512):
        data = m.grafit_context('зум', token_budget=size)
        assert len(data.encode()) <= size and json.loads(data)['truncated']


def test_feedback_anonymous_latest_vote_per_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path)
    reports.feedback('a', 'Что ищем', 'foo', False)
    reports.feedback('a', 'что  ищем', 'foo', True)
    reports.feedback('b', 'что ищем', 'foo', False)
    assert reports.feedback_stats('a') == {'rated': 1, 'useful': 1}
    assert 'ищем' not in (tmp_path / 'feedback.jsonl').read_text()


def test_benchmark_missing_or_wrong_file_not_counted_as_success(monkeypatch, projects):
    monkeypatch.setattr(m.nav, 'resolve_node', lambda *args: None)
    report = eval.quality_report(projects['a'], lambda q: [0.0], {
        'queries': [{'q': 'zoom', 'expect': 'a/f0.ts:Zoom0'}, {'q': 'zoom', 'expect': 'other.ts:Zoom0'}],
        'calls': [['A', 'B']], 'non_duplicates': [['missing', 'other']]})
    assert report['metrics']['recall@5'] == 0.5
    assert report['metrics']['calls']['recall'] == 0
    assert report['metrics']['non_duplicates']['false_positive_rate'] is None
