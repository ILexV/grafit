import json

import pytest
from tokenizers import Tokenizer, models, pre_tokenizers

from grafit import common, contracts, dupes, mcp_server as m, reports, research
from tests.test_routes import Graph


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path)
    monkeypatch.setattr(common, 'REGISTRY_PATH', tmp_path / 'projects.json')
    monkeypatch.delenv('GRAFIT_TOKENIZER', raising=False)
    monkeypatch.delenv('GRAFIT_WORKSPACE', raising=False)
    monkeypatch.setattr(m, 'USAGE_LOG', tmp_path / 'usage.jsonl')


def _row(nid, project='a', **fields):
    return {'project': project, 'node_id': nid, 'file': f'{nid}.ts', 'location': 'L1',
            'changed': False, 'label': nid + '()', **fields}


def test_session_repeat_change_removal_and_reappearance(tmp_path):
    original = _row('a', snippet='private body')
    other = _row('b')

    def diff(*rows, session='task'):
        return json.loads(research.context(rows, {'a': {'freshness': 'v1'}}, 4000,
                                           session=session, delta=True))

    first = diff(original, other)
    assert [i['change'] for i in first['items']] == ['new', 'new']
    again = diff(original, other)
    assert not again['items'] and not again['removed'] and again['unchanged'] == 2
    assert not again['freshness']
    assert again['cost']['repeats'] == 2
    assert again['cost']['excluded_source_bytes'] == len(original['snippet'])
    changed = diff({**original, 'snippet': 'updated body'}, _row('c'))
    assert changed['removed'] == [first['items'][1]['ref']]
    assert [(i['node_id'], i['change']) for i in changed['items']] == [('a', 'changed'), ('c', 'new')]
    resumed = research.resume(first['session'], ['a'])
    assert [i['ref'] for i in resumed['items']] == [i['ref'] for i in changed['items']]
    assert not any('body' in f.read_text() for f in (tmp_path / 'research').glob('*.json'))
    assert diff(other)['items'][0]['change'] == 'new'
    assert diff(original, session='separate')['items'][0]['change'] == 'new'


def test_handoff_across_roles_cannot_escape_projects_or_workspaces(monkeypatch):
    rows = [_row('same'), _row('same', 'b')]
    sources = {'a': {}, 'b': {}}
    monkeypatch.setattr(m, '_lookup', lambda *args: {'items': rows, 'sources': sources})
    first = json.loads(m.grafit_context('identify', projects=['a', 'b'], session='P-21', role='planner',
                                       detail='outline'))
    assert len(first['items']) == 2
    project = m.grafit_resume(first['session'], project='b')
    assert [r['project'] for r in project['items']] == ['b']
    assert not m.grafit_resume(first['session'], project='other')['items']
    repeated = json.loads(research.context(rows[:1], {'a': {}}, 4000, session='P-21', role='implementer',
                                           detail='outline'))
    assert repeated['unchanged'] == 1 and not repeated['items']
    full = json.loads(research.context([{**rows[0], 'snippet': 'code'}], {'a': {}}, 4000,
                                       session='P-21', role='implementer'))
    assert full['items'][0]['snippet'] == 'code'
    assert not json.loads(research.context(rows[:1], {'a': {}}, 4000, session='P-21',
                                           detail='outline'))['items']
    monkeypatch.setenv('GRAFIT_WORKSPACE', 'different-workspace')
    assert not research.resume('P-21', ['a', 'b'])['items']
    with pytest.raises(ValueError):
        research.context(rows, {'a': {}}, 4000, session='bad')
    with pytest.raises(ValueError):
        research.resume('../task', ['a'])
    with pytest.raises(ValueError):
        research.context(rows, sources, 4000, delta=True)


def test_budget_does_not_acknowledge_unseen_evidence_or_lose_removals():
    rows = [_row(str(i), snippet='код ' * 160) for i in range(4)]
    for size in (128, 380, 512):
        payload = research.context(rows, {'a': {}}, size, session='small', delta=True, compact=True)
        assert len(payload.encode()) <= size and json.loads(payload)['truncated']
        assert not research.resume('small', ['a'])['items']
    initial = json.loads(research.context(rows, {'a': {}}, 8000, session='small', delta=True))
    pending = {r['ref'] for r in initial['items']}
    assert len(pending) == 4
    for _ in rows:
        payload = research.context([], {'a': {}}, 128, session='small', delta=True)
        assert len(payload.encode()) <= 128
        removed = json.loads(payload)['removed']
        assert removed and set(removed) <= pending
        pending.difference_update(removed)
        if not pending:
            break
    assert not pending and not research.resume('small', ['a'])['items']


def test_repeated_small_requests_advance_past_complete_refs():
    rows = [_row(str(i), snippet='s' * 150) for i in range(3)]
    seen = []
    for _ in rows:
        data = json.loads(research.context(rows, {'a': {}}, 600, session='pages'))
        seen.extend(i['node_id'] for i in data['items'] if 'ref' in i)
    assert seen == ['0', '1', '2']


def test_model_tokenizer_exact_wire_budget_and_compact_refs(tmp_path):
    encoder = Tokenizer(models.WordLevel({'?': 0}, unk_token='?'))
    encoder.pre_tokenizer = pre_tokenizers.Whitespace()
    folder = tmp_path / 'tokenizers' / 'local' / 'client'
    folder.mkdir(parents=True)
    encoder.save(str(folder / 'tokenizer.json'))
    path = 'services/transactions/long-module-name.ts'
    rows = [_row(n, file=path, neighbors=[{'file': path, 'label': 'read()'}]) for n in ('read', 'write')]
    payload = research.context(rows, {'a': {}}, 800, model='local/client', compact=True)
    parsed = json.loads(payload)
    assert parsed['budget_unit'] == 'tokens' and not parsed['cost']['estimated']
    assert parsed['cost']['tokens'] == len(encoder.encode(payload).ids) <= 800
    assert payload.count(path) == 1
    assert parsed['strings'][parsed['items'][1]['neighbors'][0]['label']] == 'read()'
    assert parsed['strings'][parsed['items'][0]['file']] == path
    refs = [i['ref'] for i in parsed['items']]
    assert not json.loads(reports.context(rows, {'a': {}}, 4000, seen=refs))['items']
    with pytest.raises(ValueError):
        research.context(rows, {'a': {}}, 4000, model='../../client')


def test_priorities_survive_tight_budget_and_source_estimate_uses_unique_files(tmp_path):
    (tmp_path / 'entry.ts').write_text('x' * 1000)
    common.save_registry({'a': str(tmp_path)})
    row = _row('fn', file='entry.ts', snippet='s' * 200, tests=['t' * 200])
    dev = json.loads(research.context([row], {'a': {}}, 600, role='implementer'))
    tester = json.loads(research.context([row], {'a': {}}, 600, role='tester'))
    assert dev['items'][0]['snippet'] == row['snippet'] and 'tests' not in dev['items'][0]
    assert tester['items'][0]['tests'] == row['tests'] and 'snippet' not in tester['items'][0]
    assert dev['cost']['excluded_source_bytes'] == 800
    assert tester['cost']['excluded_source_bytes'] == 1000
    two = json.loads(research.context([row, _row('next', file='entry.ts')], {'a': {}}, 4000, role='planner'))
    assert two['cost']['excluded_source_bytes'] == 800


def test_preflight_reuses_candidates_but_targets_only_the_requested_definition(tmp_path, monkeypatch):
    graph = Graph()
    graph.node('parse', 'parse()', 'parse.ts')
    graph.node('parse2', 'parse()', 'other.ts')
    graph.node('caller', 'caller()', 'caller.ts')
    graph.node('test', 'check()', 'tests/parse.ts')
    graph.edges = [('caller', 'calls_ts', 'parse'), ('test', 'calls', 'parse')]
    rows = [_row('parse', quality='strong', score=.92, copies=[('clone()', 'clone.ts', 'L4')]),
            _row('parse2', file='other.ts', label='parse()', quality='weak', score=.81)]
    monkeypatch.setattr(m, '_graph', lambda name: (graph, name))
    monkeypatch.setattr(m, '_root', lambda name: str(tmp_path))
    monkeypatch.setattr(m, '_lookup', lambda *args: {'items': rows, 'sources': {'a': {}}, 'next_offset': None})
    monkeypatch.setattr(dupes, 'node_embedding', lambda *args: None)
    monkeypatch.setattr(reports, 'neighbors', lambda *args: [{'file': 'validator.ts', 'label': 'validate()',
                        'relation': 'calls_ts', 'confidence': 'compiler', 'direction': 'out'}])
    monkeypatch.setattr(contracts, 'links', lambda roots: [
        {'source': {'file': 'parse.ts'}, 'target': {'file': 'client.ts'}, 'contract': 'GET /parse'},
        {'source': {'file': 'other.ts'}, 'target': {'file': 'foreign.ts'}, 'contract': 'GET /other'}])
    create = m.grafit_preflight('create', project='a', description='parse input', file='new.ts')
    assert create['duplicates'][0]['copies'][0]['file'] == 'clone.ts'
    assert create['conventions'][0]['label'] == 'validate()'
    assert {r['file'] for r in create['examples']} == {'parse.ts', 'other.ts'}
    ambiguous = m.grafit_preflight('modify', project='a', symbol='parse')
    assert ambiguous['error'] and 'consumers' not in ambiguous
    modify = m.grafit_preflight('modify', project='a', file='parse.ts', symbol='parse', role='tester')
    assert modify['risks'][0]['direct'] == 1
    assert [c['confidence'] for c in modify['consumers']] == ['compiler']
    assert modify['verification']['selected'][0]['file'] == 'tests/parse.ts'
    assert [c['contract'] for c in modify['contracts']] == ['GET /parse']
    assert 'client.ts' in modify['related_files'] and 'foreign.ts' not in modify['related_files']
    with pytest.raises(ValueError):
        m.grafit_preflight('modify', project='a', symbol='@id:parse', file='other.ts')
    with pytest.raises(ValueError):
        m.grafit_preflight('create', project='a', description='parse', file='../outside.ts')
