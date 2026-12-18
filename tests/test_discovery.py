"""Поиск без служб: разные ANN-пулы, косинус лидера, профиль и адрес ошибки."""
import json

import pytest

from grafit import common, discovery, offline, search
from tests.fakes import FakeGraph, _RS
from tests.test_ranking import HybridGraph


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path)
    monkeypatch.setattr(common, 'CONFIG_PATH', tmp_path / 'config.json')
    monkeypatch.delenv('GRAFIT_OFFLINE', raising=False)
    discovery._model.cache_clear()
    yield
    discovery._model.cache_clear()


def lookup(graph, text, **options):
    return discovery.lookup(graph, options.pop('project', 'demo'), text, **{
        'embed': lambda _: [0.], 'kind': 'prod', 'k': 5, 'offset': 0, 'config': {},
        'freshness': None, 'endpoint': None, **options})


def node(nid, label, distance, path=None, loc='L1'):
    return (nid, label, 'code', path or f'src/{nid}.py', loc, distance)


def ids(result):
    return [row[0] for row in result['rows']]


def test_leader_not_nearest_vector_and_lexical_only_has_no_cosine():
    near = node('near', 'listEntries()', .11)
    exact = node('exact', '.IssueInvoice()', .25)
    result = lookup(FakeGraph([near, exact]), 'IssueInvoice')
    assert ids(result)[0] == 'exact' and result['best_dist'] == .25
    assert result['quality'] == 'strong' and result['qualities']['near'] == 'weak'
    graph = HybridGraph([near], {}, [(*exact[:5], '', 'function issueInvoice() {}', 500)])
    lexical = lookup(graph, 'IssueInvoice')
    assert ids(lexical)[0] == 'exact' and lexical['best_dist'] is None
    assert lexical['quality'] == 'strong'


class VaryingGraph(FakeGraph):
    def __init__(self, pools):
        super().__init__([])
        self.pools = pools

    def query(self, q, params=None):
        if 'vector.queryNodes' in q:
            self.nodes = self.pools[int(params['q'][0])]
        return super().query(q, params)


@pytest.mark.parametrize('first', [[], [node('miss', 'sendNotice()', .26)],
                                  [node('vague', 'BranchView()', .19)]])
def test_rewrite_rescues_weak_or_empty_and_stops_at_supported_answer(first):
    calls = []

    def vector(text):
        calls.append(text)
        return [int(text == 'access branch')]

    graph = VaryingGraph([first, [node('hit', 'BranchAccess()', .14)]])
    question = 'доступ к филиалу'
    result = lookup(graph, question, embed=vector)
    assert ids(result) == ['hit'] and result['quality'] == 'strong'
    assert calls == [question, 'access branch']
    disabled = lookup(graph, question, embed=vector, rewrite=False)
    assert ids(disabled) == [r[0] for r in first]
    assert len(calls) == 3


def test_unsuccessful_rewrites_bounded_unique_and_never_replace_better_original():
    calls = []
    graph = VaryingGraph([[node('weak', 'send()', .18)], []])

    def vector(text):
        calls.append(text)
        return [int(len(calls) > 1)]

    result = lookup(graph, 'где скачать файл', embed=vector)
    assert ids(result) == ['weak'] and 1 < len(calls) <= 3
    assert len(calls) == len(set(calls))


def test_profiles_scope_by_project_language_model_and_live_background():
    graph = FakeGraph([node('x', 'BranchAccess()', .185)])
    profile = {'project': 'demo', 'language': 'ru', 'model': 'e5',
               'strong': .19, 'none': .23, 'gap': .01}
    cfg = {'model': 'e5', 'search': {'thresholds': [profile]}}
    text = 'доступ к филиалу'
    assert lookup(graph, text, config=cfg)['quality'] == 'strong'
    for other in ({'project': 'else'}, {'language': 'en'}, {'config': {**cfg, 'model': 'other'}}):
        result = lookup(graph, text, **{'config': cfg, **other})
        assert result['quality'] == 'weak'
    compact = FakeGraph([node(f'a{i}', f'Access{i}', .14 + i / 1000) for i in range(20)])
    broad = FakeGraph([node(f'b{i}', f'Access{i}', .35 + i / 1000) for i in range(20)])
    compact_limit = lookup(compact, 'access', config=cfg)['thresholds']['none']
    broad_limit = lookup(broad, 'access', config=cfg)['thresholds']['none']
    assert compact_limit < broad_limit < lookup(broad, 'access', config={'model': 'bge'})['thresholds']['none']


def test_project_dictionary_bidirectional_short_alias_and_fulltext_only():
    cfg = {'search': {'projects': {'demo': {'dictionary': {'ЛК': ['личный кабинет', 'AccountDashboard']}}}}}
    graph = HybridGraph([], {}, [('dash', 'AccountDashboard()', 'code', 'src/view.ts', 'L3', '',
                                  'function AccountDashboard() {}', 9)])
    answer = lookup(graph, 'ЛК', config=cfg, rewrite=False)
    assert ids(answer) == ['dash'] and 'словарь проекта' in answer['reasons']['dash']
    assert not ids(lookup(graph, 'ЛК', project='other', config=cfg))
    assert not ids(lookup(graph, 'ёлка', config=cfg))
    graph = FakeGraph([node('wrong', 'open()', .15), node('short', 'ЛК()', .18)])
    assert ids(lookup(graph, 'личный кабинет', config=cfg))[0] == 'short'


@pytest.mark.parametrize('trace', [
    'Traceback (most recent call last):\n  File "/repo/src/main.py", line 7, in main\n'
    '  File "/repo/src/job.py", line 22, in submit\nValueError: bad amount',
    'TypeError: bad amount\n    at Object.submit (/repo/src/job.py:22:7)\n    at main (src/main.py:7:1)',
    r'System.ArgumentException: bad amount' + '\n' + r'   at App.Job.submit() in C:\repo\src\job.py:line 22',
    'java.lang.IllegalArgumentException: bad amount\n   at com.app.Job.submit(job.py:22)',
])
def test_trace_prefers_innermost_matching_file_and_range(trace):
    graph = FakeGraph([node('caller', 'main()', .1, 'src/main.py', 'L7'),
                       node('decoy', 'submit()', .12, 'src/other.py', 'L20-L24'),
                       node('wrong', 'other()', .13, 'src/job.py', 'L3-L6'),
                       node('origin', 'submit()', .22, 'src/job.py', 'L20-L24')])
    result = lookup(graph, trace)
    assert ids(result)[0] == 'origin' and result['quality'] == 'strong'
    assert result['best_dist'] == .22


def test_frame_outside_vector_pool_has_no_fabricated_cosine():
    class FileGraph(FakeGraph):
        def query(self, q, params=None):
            if 'files' in (params or {}):
                return _RS([('source', 'commit()', 'code', 'billing/ledger.py', 'L31-L39', '',
                             'def commit(): pass', None)] if 'ledger.py' in params['files'] else [])
            return super().query(q, params)

    graph = FileGraph([node(f'x{i}', f'Action{i}()', .12) for i in range(search.VEC_POOL)])
    result = lookup(graph, 'ValueError: cannot post\n    at commit (billing/ledger.py:37:2)')
    assert ids(result)[0] == 'source' and result['best_dist'] is None
    assert result['quality'] == 'strong'
    assert 'source' not in ids(lookup(graph, 'at commit (billing/ledger.py:37:2)',
                                      exclude=['path:billing/**']))


def test_exception_message_finds_throw_site_not_catcher():
    graph = FakeGraph([node('catch', 'catchError()', .11), node('throw', 'validate()', .23)],
                      texts={'catch': 'except BillingError as err: log(err)',
                             'throw': 'raise BillingError("invalid customer code")'})
    result = lookup(graph, 'BillingError: invalid customer code')
    assert ids(result)[0] == 'throw' and result['quality'] == 'strong'


def test_exclusions_apply_before_ranking_and_to_graph_lexical_and_rewrites():
    graph = HybridGraph([node('test', 'auth()', .08, 'tests/login.test.ts'),
                         node('mobile', 'auth()', .09, 'apps/mobile/login.ts'),
                         node('old', 'auth()', .10, 'old/auth.ts'),
                         node('keep', 'auth()', .18, 'server/login.ts'),
                         node('unsafe', 'auth()', .08, '.env.local')], {},
                        indexed=[('index', 'auth()', 'code', 'android/auth.kt', 'L8', '', 'auth', 200)],
                        edges=[('calls', 'keep', 'edge', 'auth()', 'code', 'ios/auth.swift', 'L6', '', 'auth()')])
    calls = []
    result = lookup(graph, 'найди авторизацию, но не тесты и не мобильный клиент', kind='all',
                    embed=lambda text: calls.append(text) or [0.], exclude=['path:old/**'])
    assert ids(result) == ['keep'] and calls[0] == 'найди авторизацию'
    assert all('мобильн' not in text and 'тест' not in text for text in calls)
    assert not ids(lookup(graph, 'auth -tests -mobile', kind='all', exclude=['label:auth']))
    with pytest.raises(ValueError):
        lookup(graph, 'без тестов')


def test_auto_uses_optional_model_only_for_ambiguity_and_updates_leader(monkeypatch):
    calls = []

    class Encoder:
        def rerank(self, question, docs):
            calls.append(question)
            return [float('second' in doc) for doc in docs]

    monkeypatch.setattr(search, 'get_reranker', lambda **_: (Encoder(), 'local'))
    cfg = {'search': {'reranker': True}}
    graph = FakeGraph([node('first', 'sendAlert()', .17), node('second', 'sendEmail()', .19)])
    assert ids(lookup(graph, 'sendAlert', config=cfg))[0] == 'first'
    assert ids(lookup(graph, 'send report', config=cfg, rerank='off'))[0] == 'first'
    result = lookup(graph, 'send report', config=cfg, k=1)
    assert calls == ['send report'] and ids(result)[0] == 'second'
    assert result['best_dist'] == .19 and result['quality'] == result['qualities']['second']


def test_missing_offline_model_auto_falls_back_explicit_on_fails(monkeypatch):
    monkeypatch.setenv('GRAFIT_OFFLINE', '1')
    monkeypatch.setattr(offline, 'has_reranker', lambda: False)
    graph = FakeGraph([node('a', 'sendAlert()', .17), node('b', 'sendEmail()', .19)])
    result = lookup(graph, 'send report')
    assert ids(result) == ['a', 'b'] and result['strategy']['reranker'] == 'unavailable'
    with pytest.raises(ValueError, match='offline'):
        lookup(graph, 'send report', rerank='on')


def test_paging_freezes_prefix_even_when_wider_ann_reorders_results():
    class ChangingPool(FakeGraph):
        def query(self, q, params=None):
            result = super().query(q, params)
            if 'vector.queryNodes' in q and params['cand'] > search.VEC_POOL:
                result.result_set.insert(0, (*node('late', 'BestMatch()', .01)[:5], '', 'late', .01))
            return result

    graph = ChangingPool([node(f'n{i}', f'Task{i}()', .13 + i / 5000) for i in range(280)])
    options = {'rewrite': False, 'rerank': 'off'}
    whole = ids(lookup(graph, 'BestMatch', k=300, **options))
    stitched = []
    for size in [3, 31, 2, 84, 49, 100, 51]:
        offset = len(stitched)
        page = lookup(graph, 'BestMatch', offset=offset, k=size, **options)
        stitched.extend(ids(page)[offset:offset + size])
    assert stitched == whole and len(set(whole)) == len(whole) == 281
    assert whole.index('late') >= 32


def test_mcp_routes_negative_terms_and_returns_real_leader(monkeypatch, tmp_path):
    from grafit import mcp_server as server
    graph = FakeGraph([node('near', 'CancelInvoice()', .09), node('hit', 'SaveInvoice()', .18),
                       node('mobile', 'SaveInvoice()', .08, 'mobile/job.py')])
    monkeypatch.setattr(server, '_graph', lambda project: (graph, project))
    monkeypatch.setattr(server, '_embed', lambda text: ([0.], {}))
    monkeypatch.setattr(common, 'graph_freshness', lambda *args: {'state': 'unknown'})
    monkeypatch.setattr(server, 'USAGE_LOG', tmp_path / 'usage.jsonl')
    data = json.loads(server.grafit_search('SaveInvoice', project='demo', output='json',
                                           exclude=['mobile'], neighbors=0, k=1))
    hit = data['items'][0]
    assert hit['node_id'] == 'hit' and hit['score'] == .82
    assert '0.82' in data['sources']['demo']['verdict']
