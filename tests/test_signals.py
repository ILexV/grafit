"""Проверки подтверждения по реальному diff, изоляции разметки и знаменателей статистики."""
import json
import os

import pytest

from grafit import common, insights, query_cache, reports, review_git, signals, telemetry
from tests.test_insights import _Graph, _commit, repo


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    path = tmp_path / '.scratch'
    monkeypatch.setattr(common, 'HOME', path)
    monkeypatch.setenv('GRAFIT_AGENT_ID', 'private-agent')
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    return path


_HIT = {'project': 'app', 'node_id': 'private-id', 'file': 'util.py', 'label': 'compute_total()',
        'snippet': 'private-source', 'type': 'code'}
_QUERY = 'private question'


def test_propose_only_after_new_call_and_rank_only_after_confirmation(repo, home, monkeypatch):
    _commit(repo, **{'util.py': 'def compute_total(amount): return amount\n', 'first.py': 'pass\n',
                     'caller.py': 'from util import compute_total\n'})
    # В окружение помещается только один из двух неизменённых файлов.
    monkeypatch.setattr(review_git, '_SCAN_FILES', 2)
    signals.observe('app', _QUERY, [_HIT, dict(_HIT, node_id='other', project='elsewhere')])
    caller = repo / 'caller.py'
    caller.write_text('from util import compute_total\nvalue = compute_total(10)\n')
    report = insights.review_diff(_Graph(), repo, 'HEAD', project='app')['reuse']
    assert report['observed'] == 1 and report['partial']
    proposal, = report['suggestions']
    assert proposal['from'] == 'caller.py' and proposal['to'] == 'util.py'
    assert signals.assess('app', repo)['reuse']['suggestions'][0]['node_id'] == 'private-id'
    assert not query_cache.confirmed('app', _QUERY)
    assert reports.feedback_stats('app')['rated'] == 0
    persisted = b''.join(p.read_bytes() for p in home.rglob('*') if p.is_file())
    for raw in (b'private-id', b'private-agent', b'private question', b'private-source', b'compute_total', b'util.py'):
        assert raw not in persisted
    token = proposal['confirmation_id']
    with pytest.raises(ValueError):
        signals.confirm('elsewhere', token, True)
    with pytest.raises(ValueError):
        signals.confirm('app', token[1:], True)
    with monkeypatch.context() as m:
        m.setenv('GRAFIT_AGENT_ID', 'different-agent')
        assert not signals.assess('app', repo)['reuse']['suggestions']
        with pytest.raises(ValueError):
            signals.confirm('app', token, True)
    signals.confirm('app', token, True)
    assert query_cache.confirmed('app', 'PRIVATE   question') == {'private-id': True}
    assert not signals.assess('app', repo)['reuse']['suggestions']
    assert _QUERY not in (home / 'feedback.jsonl').read_text()


def test_opening_or_mentioning_a_result_is_not_reuse(repo):
    _commit(repo, **{'util.py': 'def compute_total(): pass\n',
                     'old.py': 'from util import compute_total\ncompute_total()\n'})
    signals.observe('app', _QUERY, [_HIT])
    (repo / 'old.py').write_text('from util import compute_total\ncompute_total()\npass\n')
    (repo / 'caller.py').write_text('from util import compute_total\n# compute_total()\nx="compute_total()"\n')
    (repo / 'other.py').write_text('from elsewhere import compute_total\ncompute_total()\n')
    (repo / 'previous.py').write_text('from util import compute_total\ncompute_total()\n')
    os.utime(repo / 'previous.py', (1, 1))
    assert not signals.assess('app', repo)['reuse']['suggestions']
    assert not query_cache.confirmed('app', _QUERY)


def test_opt_out_expiry_and_unwritable_history(repo, home, monkeypatch):
    _commit(repo, **{'util.py': 'def compute_total(): pass\n'})
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '0')
    signals.observe('app', _QUERY, [_HIT])
    assert not signals.assess('app', repo)['reuse']['logging'] and not home.exists()
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    home.write_text('untouched')
    signals.observe('app', _QUERY, [_HIT])
    assert home.read_text() == 'untouched'
    home.unlink()
    signals.observe('app', _QUERY, [_HIT])
    (repo / 'new.py').write_text('from util import compute_total\ncompute_total()\n')
    token = signals.assess('app', repo)['reuse']['suggestions'][0]['confirmation_id']
    now = signals.time.time()
    monkeypatch.setattr(signals.time, 'time', lambda: now + 86401)
    assert not signals.assess('app', repo)['reuse']['suggestions']
    with pytest.raises(ValueError):
        signals.confirm('app', token, True)


def test_duplicate_hypotheses_are_not_votes_and_reversed_pairs_share_one_vote(repo, home):
    pair = {'a': ('Run()', 'IRunner.cs', 'L1'), 'b': ('Run()', 'Runner.cs', 'L3'),
            'dist': .04, 'jaccard': .01}
    reverse = dict(pair, a=pair['b'], b=pair['a'])
    clone = {'a': ('Format()', 'A.cs', 'L5'), 'b': ('Pretty()', 'B.cs', 'L7'), 'dist': .01, 'jaccard': .93}
    hidden = dict(pair, a=('secret', '../outside.cs', 'L5'))
    data = signals.assess('app', repo, pairs=[clone, hidden, pair, reverse], limit=1)['duplicates']
    assert data['pairs'] == 2 and data['suspected'] == 1 and data['rated'] == 0
    assert data['false_positive_share_of_rated'] is None
    candidate, = data['items']
    assert 'interface_contract' in candidate['reasons'] and candidate['duplicate'] is None
    signals.confirm('app', candidate['confirmation_id'], False)
    result = signals.assess('app', repo, pairs=[reverse, clone])
    assert result['explicit_feedback']['rated'] == 0
    assert result['duplicates']['false_positives'] == 1
    assert result['duplicates']['false_positive_share_of_rated'] == 1
    assert result['duplicates']['false_positives_by_reason']['interface_contract'] == 1
    assert 'Runner.cs' not in (home / 'signals' / 'duplicates.jsonl').read_text()
    assert signals.assess('other', repo, pairs=[pair])['duplicates']['rated'] == 0
    signals.confirm('app', candidate['confirmation_id'], True)
    assert signals.assess('app', repo, pairs=[pair])['duplicates']['false_positives'] == 0


def test_json_does_not_dilute_code_coverage_or_trigger_code_warnings(repo, monkeypatch):
    _commit(repo, **{'src/index.ts': 'export const flag = 1', 'locales/de/common.json': '{}',
                     'strings.en-US.json': '{}', 'appsettings.json': '{}', 'config/runtime.json': '{}',
                     'fixtures/data.json': '{}', 'ignored.py': 'pass', '.graphifyignore': 'ignored.py\n'})
    monkeypatch.setattr(common, 'graph_freshness', lambda _: {'graph': {'root': str(repo)}})
    graph = _Graph(answers={'count(n.embedding)': [(3, 3, 3)], 'count(DISTINCT n)': [(3,)],
                            'r.relation AS rel': [('calls', 2)],
                            'sum(CASE': [('src/index.ts', 2, 0), ('appsettings.json', 1, 1)]})
    report = insights.health(graph, 'app')
    coverage = report['file_coverage']
    assert coverage['expected'] == 1 and coverage['percent'] == 100 and not report['warnings']
    assert coverage['by_type']['locale']['missing'] == 2
    assert coverage['by_type']['config']['percent'] == 50
    assert coverage['by_type']['data_json']['missing'] == 1
    assert coverage['by_extension']['.json']['expected'] == 5
    assert report['code_files'] == 1 and report['code_nodes'] == 2 and not report['code_without_location']


def test_legacy_calls_do_not_inflate_observable_query_denominators(tmp_path):
    path = tmp_path / 'calls.jsonl'
    search = {'project': 'app', 'tool': 'grafit_search', 'n': 0}
    new = {**search, **telemetry.annotate('app', 'grafit_search', _QUERY)}
    rows = [search, dict(search, query_hash='a' * 24), new,
            dict(new, grafit_version='9.1.4', schema_version=telemetry.SCHEMA_VERSION + 1),
            dict(new, project='app,other')]
    path.write_text('\n'.join(map(json.dumps, rows)) + '\n{invalid')
    result = telemetry.summary(path, ['app'])
    assert result['search_calls'] == 4 and result['searches'] == result['empty'] == 3
    assert result['versions']['legacy']['untracked_searches'] == 1
    assert result['versions']['9.1.4']['calls'] == 1
    assert result['schemas']['legacy']['searches'] == 1
    assert result['schemas'][str(new['schema_version'])]['calls'] == 1
    assert _QUERY not in path.read_text()
