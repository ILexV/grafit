import json

import pytest
from tokenizers import Tokenizer, models, pre_tokenizers

from grafit import assist, flow, mcp_server as m, reports, telemetry
from tests.test_insights import _commit, repo
from tests.test_routes import Graph


def test_select_minimum_without_downgrading_direct_links():
    # Жадный выбор a потребовал бы ещё два файла. b+c покрывают все шесть символов.
    names = {'a': '1234', 'b': '125', 'c': '346'}
    targets = {i: [{'sf': file, 'depth': 1, 'confidence': 'direct'} for file, covers in names.items()
                   if i in covers] for i in '1234567'}
    targets['7'].append({'sf': 'd', 'depth': 2, 'confidence': 'indirect'})
    targets['7'].append({'sf': 'c', 'depth': 1, 'confidence': 'inferred'})
    targets['8'] = []
    result = assist.select_tests(targets)
    assert [r['file'] for r in result['selected']] == ['b', 'c', 'd']
    assert result['minimum'] and result['unmatched'] == ['8']
    assert [r['target'] for r in result['missing_direct_tests']] == ['7', '8']


def test_lcov_uncovered_changed_branch_and_new_file_only(repo):
    _commit(repo, **{'a.py': 'def value(a):\n    return a\n'})
    (repo / 'a.py').write_text('def value(a):\n    return a or 3\n')
    (repo / 'b.py').write_text('def extra(): pass\n')
    (repo / 'lcov.info').write_text('SF:a.py\nDA:1,0\nDA:2,1\nBRDA:2,0,0,1\nBRDA:2,0,1,-\nend_of_record\n'
                                   'SF:b.py\nDA:1,0\nend_of_record\nSF:other.py\nDA:4,0\n')
    data = {'files': [{'sf': 'a.py', 'status': 'M'}, {'sf': 'b.py', 'status': '?'}], 'base': 'HEAD'}
    gaps = assist.coverage_gaps(repo, 'lcov.info', data)
    assert gaps['missed'] == [{'file': 'a.py', 'line': 2, 'branch': '0:1'},
                              {'file': 'b.py', 'line': 1, 'branch': None}]
    with pytest.raises(ValueError):
        assist.coverage_gaps(repo, '../other.info', data)


def test_history_excludes_files_already_in_task(repo):
    for n in range(2):
        _commit(repo, **{f'{name}.py': f'x = {n}\n' for name in ('process', 'schema', 'call')})
    result = assist.related_changes(repo, ['process.py', 'call.py'], 5)
    assert [row['file'] for row in result['candidates']] == ['schema.py']
    assert {r['with'] for r in result['candidates'][0]['evidence']} == {'process.py', 'call.py'}


def test_follow_writes_to_consumers_not_other_writers(tmp_path):
    graph = Graph()
    for name in ('write', 'other', 'users', 'load', 'display'):
        graph.node(name, name, name + '.ts')
    graph.edges = [('write', 'writes_table', 'users'), ('other', 'writes_table', 'users'),
                   ('load', 'reads_table', 'users'), ('load', 'calls_roslyn', 'display')]
    def steps(name, reverse):
        return flow.trace({'a': graph}, {'a': tmp_path}, 'a', name, reverse=reverse)['steps']
    forward = steps('write', False)
    assert [s['id'] for s in forward] == ['users', 'load', 'display']
    assert forward[-1]['confidence'] == 'inferred'
    assert {s['id'] for s in steps('load', True)} == {'users', 'write', 'other'}


def test_http_response_flows_to_matching_ui_not_sibling(tmp_path):
    roots = {'api': tmp_path / 'api', 'ui': tmp_path / 'ui'}
    graphs = {name: Graph() for name in roots}
    for root in roots.values():
        root.mkdir()
    (roots['api'] / 'handler.ts').write_text("router.get('/orders/:id', getOrder)")
    (roots['ui'] / 'ui.ts').write_text("function save() { return true; }\n"
                                        "function load() { return fetch('/orders/1'); }")
    graphs['api'].node('order', 'getOrder', 'handler.ts', 'L1')
    graphs['ui'].node('load', 'load', 'ui.ts', 'L2-L2')
    graphs['ui'].node('save', 'save', 'ui.ts', 'L1-L1')
    forward = flow.trace(graphs, roots, 'api', 'getOrder')['steps']
    assert [(s['id'], s['relation'], s['confidence']) for s in forward] == [('load', 'http_response', 'inferred')]
    assert flow.trace(graphs, roots, 'ui', 'load', reverse=True)['steps'][0]['id'] == 'order'
    assert not flow.trace(graphs, roots, 'ui', 'save')['steps']


def test_convention_support_counts_files_not_matches(monkeypatch):
    rows = [{'node_id': i, 'file': i + '.ts', 'label': i, 'changed': False} for i in 'aabc']
    monkeypatch.setattr(reports, 'neighbors', lambda graph, i, k: [] if i == 'c' else [
        {'label': 'checkAccess', 'relation': 'calls_ts', 'file': 'access.ts',
         'confidence': 'compiler', 'direction': 'out'}])
    report = assist.conventions(None, rows, 4)
    assert report['inconsistencies'] == [{'file': 'c.ts', 'symbol': 'c', 'missing_rule': 0}]
    assert report['examples'][0]['shared_rules'] == 1
    assert not assist.conventions(None, rows[:2], 4)['conventions']


def test_token_budget_disables_encoder_truncation_and_keeps_new_evidence(tmp_path, monkeypatch):
    encoder = Tokenizer(models.WordLevel({'?': 0}, unk_token='?'))
    encoder.pre_tokenizer = pre_tokenizers.Whitespace()
    file = tmp_path / 'tokenizer.json'
    encoder.enable_truncation(20)
    encoder.save(str(file))
    encoder.no_truncation()
    monkeypatch.setenv('GRAFIT_TOKENIZER', str(file))
    row = dict(project='a', file='f.py', location='L5', label='запись', node_id='a', changed=False)
    row['snippet'] = 'проверка ' * 200
    payload = reports.context([row], {}, 128)
    assert len(encoder.encode(payload).ids) <= 128
    assert json.loads(payload)['truncated'] and 'ref' not in json.loads(payload)['items'][0]
    payload = json.loads(reports.context([row], {}, 400))
    ref = payload['items'][0]['ref']
    assert payload['budget_unit'] == 'tokens'
    assert json.loads(reports.context([row], {}, 400, seen=[ref]))['items'] == []
    row['changed'] = True
    assert json.loads(reports.context([row], {}, 400, seen=[ref]))['items'][0]['changed']


def test_outline_avoids_source_and_expansion(monkeypatch):
    def lookup(q, p, ps, k, kind, offset, snippet, neighbors):
        assert not snippet and not neighbors
        return {'items': [dict(project='p', file='a.py', location='L1', label='a', node_id='1',
                               changed=False, reasons=['body'])], 'sources': {'p': {}}}
    monkeypatch.setattr(m, '_lookup', lookup)
    payload = json.loads(m.grafit_context('зум', detail='outline'))
    assert 'reasons' not in payload['items'][0]
    ref = payload['items'][0]['ref']
    assert json.loads(m.grafit_context('зум', detail='outline', seen=[ref]))['unchanged'] == 1


def test_private_usage_separates_agents_and_scopes(tmp_path, monkeypatch):
    log = tmp_path / 'usage.jsonl'
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    monkeypatch.setattr(m, 'USAGE_LOG', log)
    monkeypatch.setattr(telemetry, '_previous', telemetry.OrderedDict())
    @m._logged
    def grafit_search(question, project):
        m._stat_set(n=0)
    for agent, text, proj in [('alice', 'invoice search card', 'a'), ('bob', 'invoice search menu', 'a'),
                              ('alice', 'invoice search fields', 'a'), ('alice', 'invoice search total', 'b')]:
        monkeypatch.setenv('GRAFIT_AGENT_ID', agent)
        grafit_search(question=text, project=proj)
    data = telemetry.summary(log, ['a'], ['alice'])
    assert data['agent_calls'] == {'alice': 2} and data['searches'] == 3
    assert data['possible_reformulations'] == 1 and data['empty'] == 3
    assert 'alice' not in log.read_text() and 'invoice' not in log.read_text()
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '0')
    grafit_search(question='invoice search hidden', project='a')
    assert telemetry.summary(log, ['a'])['calls'] == 3
