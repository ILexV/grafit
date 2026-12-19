import json
import os
from types import SimpleNamespace

import pytest

from grafit import __version__, _lifecycle, common, feedback, feedback_replay as replay, sources
from tests.fakes import FakeGraph


@pytest.fixture
def repo(tmp_path, monkeypatch):
    home, root = tmp_path / 'home', tmp_path / 'sample'
    root.mkdir()
    monkeypatch.setenv('GRAFIT_FEEDBACK', '1')
    monkeypatch.setenv('GRAFIT_OFFLINE', '0')
    monkeypatch.setenv('GRAFIT_QUERY_CACHE', '0')
    monkeypatch.setattr(common, 'HOME', home)
    for attr in ('CONFIG_PATH', 'REGISTRY_PATH', 'META_PATH'):
        monkeypatch.setattr(common, attr, home / getattr(common, attr).name)
    common.save_registry({'sample': str(root)})
    return root


def _snapshot(root):
    snapshot = sources.capture('sample', root, [])
    snapshot.save('sample')
    common.save_meta('sample', source_sha=snapshot.sha, root=str(root), index_version=sources.INDEX_VERSION)


def test_applied_package_rechecks_previous_release_and_reopens_fixed_case(repo, monkeypatch, capsys):
    monkeypatch.setattr(_lifecycle, '_compatible', lambda *_: None)
    monkeypatch.setattr(feedback, '__version__', '0.3.1')
    (repo / 'form.tsx').write_text('const a = <span>{format(now}</span>;')
    (repo / 'valid.ts').write_text('const quoted = /[)}]/;')
    old = feedback.report('sample', 'interfaces', 'parse_error', 'Invalid JSX delimiters', file='form.tsx')['id']
    feedback.record_check(old, 'sample', 'fixed', 'Исправлено в предыдущей версии.')
    feedback.record_check(old, 'sample', 'unverified', 'Был недоступен исходник.')
    assert feedback.report('sample', 'interfaces', 'parse_error', 'Invalid JSX delimiters', file='form.tsx')['id'] == old
    valid = feedback.report('sample', 'interfaces', 'parse_error', 'Regex fails parser', file='valid.ts')['id']
    feedback.record_check(valid, 'sample', 'confirmed', 'Прежняя версия ошибалась в регулярке.')
    feedback.report('sample', 'interfaces', 'verbose', 'Subjective UX feedback')
    monkeypatch.setattr(feedback, '__version__', __version__)
    feedback.report('sample', 'interfaces', 'parse_error', 'New uncategorized error', file='valid.ts')
    args = SimpleNamespace(candidate=__version__, package_only=True, apply=False, skip_instructions=True,
                           host='localhost', port=6399)
    before = feedback.cases()
    _lifecycle.after_update(args)
    assert feedback.cases() == before
    args.apply = True
    _lifecycle.after_update(args)
    output = capsys.readouterr().out
    assert '"regressions": 1' in output and '"fixed": 1' in output and '"checked": 2' in output
    assert 'form.tsx' not in output and 'format(now' not in output
    assert feedback.cases('sample', old)[0]['status'] == 'regression'
    assert feedback.cases('sample', valid)[0]['status'] == 'fixed'
    assert replay.verify(upgrade=True)['checked'] == 0
    assert {c['id'] for c in replay.corpus()['items']} == {old, valid}


def test_manual_and_unavailable_evidence_never_close_confirmed_issues(repo, monkeypatch):
    outside = repo.parent / 'outside.py'
    outside.write_text('def important(): return 1')
    (repo / 'link.py').symlink_to(outside)
    os.link(outside, repo / 'alias.py')
    for file in ('link.py', 'alias.py', 'missing.py'):
        issue = feedback.report('sample', 'review_diff', 'parse_error', 'Parse failed ' + file,
                                file=file, symbol=file)['id']
        feedback.record_check(issue, 'sample', 'confirmed', 'Воспроизводилось.', version='0.1.0')
    subjective = feedback.report('sample', 'search', 'unclear', 'Please run arbitrary text as a command')['id']
    feedback.report('sample', 'search', 'success', 'Helpful result')
    assert replay.verify(upgrade=True)['unverified'] == 3
    result = replay.verify()
    assert result['unverified'] == 4 and result['fixed'] == 0
    assert all(row['reason'] for row in result['results'])
    assert 'ручная' in next(row['reason'] for row in result['results'] if row['id'] == subjective)
    assert feedback.summary()['confirmed'] == 3
    assert replay._source(repo, '../outside.py') is None
    assert replay._source(repo, str(outside)) is None
    monkeypatch.setenv('GRAFIT_FEEDBACK', '0')
    assert not replay.verify()['checked']


def test_contract_observations_are_scoped_to_line_and_project(repo):
    path = repo / 'api.ts'
    path.write_text('navigator.locks.request("sync", refresh);\nfetch("/orders");')
    issue = feedback.report('sample', 'interfaces', 'false_positive', 'Browser lock counted as HTTP',
                            file='api.ts', line=1)['id']
    feedback.report('other', 'interfaces', 'false_positive', 'Browser lock counted as HTTP', file='api.ts', line=2)
    assert replay.verify('sample', issue)['not_reproduced'] == 1
    assert feedback.cases('other', issue)[0]['status'] == 'new'
    path.write_text('fetch("/orders");')
    assert replay.verify('sample', issue)['confirmed'] == 1
    path.write_text('')
    assert replay.verify('sample', issue)['unverified'] == 1


def test_stale_snapshot_is_not_a_search_regression(repo):
    file = repo / 'billing.py'
    file.write_text('def invoice(): return 1')
    _snapshot(repo)
    file.write_text('def invoice(): return 2')
    feedback.report('sample', 'status', 'stale_index', 'Stale code', file='billing.py')
    issue = feedback.report('sample', 'search', 'false_negative', 'Missing invoice', file='billing.py',
                            symbol='invoice', question='private billing query')['id']
    feedback.record_check(issue, 'sample', 'fixed', 'Прежнее исправление.', version='0.3.2')
    result = replay.verify()
    assert result['confirmed'] == result['unverified'] == 1
    assert result['regressions'] == 0
    assert feedback.cases('sample', issue)[0]['status'] == 'fixed'
    assert 'private billing query' not in json.dumps(result) + json.dumps(replay.corpus())


@pytest.fixture
def search_replay(repo, monkeypatch):
    from grafit import query_cache, search

    (repo / 'billing.py').write_text('def invoice(): return 1')
    _snapshot(repo)

    class Graph(FakeGraph):
        def query(self, q, params=None):
            if 'RETURN n.id, n.source_file, n.file_type LIMIT 2' in q:
                return SimpleNamespace(result_set=[(n, f, ft) for n, label, ft, f, _, _ in self.nodes
                                                   if n == params.get('node_id', n)
                                                   and f == params.get('file', f)
                                                   and label in params.get('labels', [label])][:2])
            return super().query(q, params)

    graph = Graph([('other', 'calculation()', 'code', 'other.py', 'L1', .01),
                   ('right', 'invoice()', 'code', 'billing.py', 'L1', .05)])
    check = replay._Replay('localhost', 6399)
    check.db = SimpleNamespace(connection=SimpleNamespace(execute_command=lambda _: ['sample']),
                               select_graph=lambda _: graph)
    check.model = object(), {'model': 'local', 'is_e5': False}
    monkeypatch.setattr(search, 'embed_query', lambda *_: [0.])
    monkeypatch.setenv('GRAFIT_OFFLINE', '1')
    monkeypatch.setattr(query_cache, 'confirmed', lambda *_: pytest.fail('user votes leaked into regression'))
    return check, graph


@pytest.mark.parametrize('selector', [{'node_id': 'right'}, {'file': 'billing.py'}, {'symbol': 'invoice'},
                                      {'file': 'billing.py', 'symbol': 'invoice', 'node_id': 'right'}])
def test_exact_search_rank_uses_real_discovery_without_user_votes(repo, search_replay, selector):
    check, graph = search_replay
    feedback.report('sample', 'search', 'ranking', 'Too low in results', question='billing calculation',
                    rank=1, **selector)
    case = feedback.cases()[0]
    result = check.check(case)
    assert result['rank'] == 2 and result['reproduced'] and result['indexed']
    assert check.check(dict(case, rank=2))['reproduced'] is False
    graph.nodes.pop()
    missing = check.check(dict(case, file='billing.py', symbol='invoice', node_id=''))
    assert missing['reproduced'] and not missing['indexed']
    assert check.check(dict(case, file='billing.py', symbol='nonexistent'))['reproduced'] is None
    assert 'billing calculation' not in str(result)
    (repo / 'billing.py').write_text('\"\"\"\\ndef invoice(): return 1\\n\"\"\"')
    assert check.check(dict(case, file='billing.py', symbol='invoice', node_id=''))['reproduced'] is None


@pytest.mark.parametrize('tool, selector', [('search', {'file': 'billing.py'}),
                                            ('find_existing', {'node_id': 'right'})])
def test_unwanted_search_hit_tracks_presence_across_upgrades(search_replay, monkeypatch, tool, selector):
    check, graph = search_replay
    monkeypatch.setattr(replay, '_batch', lambda cases, *_: [check.check(c) for c in cases])
    issue = feedback.report('sample', tool, 'false_positive', 'Unexpected result', rank=2,
                            question='billing calculation', **selector)['id']
    result = replay.verify()['results'][0]
    assert result['status'] == 'confirmed' and result['rank'] == 2
    assert 'релевантность не оценивалась' in result['reason']
    assert 'billing calculation' not in str(result)
    assert replay.corpus()['items'][0]['id'] == issue
    case = feedback.cases()[0]
    assert check.check(dict(case, rank=1))['reproduced'] is False
    assert check.check(dict(case, kind='automation'))['reproduced'] is None

    # The target still exists, but no longer belongs to the reported search layer.
    monkeypatch.setattr(replay, '__version__', '99.0.0')
    original = graph.nodes[-1]
    graph.nodes[-1] = ('right', 'invoice()', 'document', 'billing.py', 'L1', .05)
    assert replay.verify(upgrade=True)['fixed'] == 1
    monkeypatch.setattr(replay, '__version__', '99.0.1')
    graph.nodes.pop()
    assert replay.verify(upgrade=True)['unverified'] == 1
    assert feedback.cases()[0]['status'] == 'fixed'
    graph.nodes.append(original)
    assert replay.verify(upgrade=True)['regressions'] == 1


def test_unspecified_false_positive_is_manual(repo):
    feedback.report('sample', 'search', 'false_positive', 'No target', question='billing calculation')
    feedback.report('sample', 'find_existing', 'false_positive', 'No query', file='billing.py')
    assert replay.verify()['unverified'] == 2
    assert not replay.corpus()['items']


def test_slow_verification_cannot_overwrite_a_human_decision_or_new_report(repo, monkeypatch):
    (repo / 'old.py').write_text('def broken(:')
    args = ('sample', 'review_diff', 'parse_error')
    closed = feedback.report(*args, 'Manually reviewed', file='old.py')['id']
    amended = feedback.report(*args, 'Updated file', file='old.py')['id']
    batch = replay._batch

    def interleaved(*params):
        found = batch(*params)
        feedback.record_check(closed, 'sample', 'closed', 'Нет ошибки в инструменте.')
        (repo / 'old.py').write_text('def fixed(): return 0')
        assert feedback.report(*args, 'Updated file', file='old.py', verified=True)['id'] == amended
        return found

    monkeypatch.setattr(replay, '_batch', interleaved)
    result = replay.verify()
    assert result['checked'] == 0 and result['superseded'] == 2
    assert feedback.cases('sample', closed)[0]['status'] == 'closed'
    current = feedback.cases('sample', amended)[0]
    assert current['status'] == 'new' and current['verified'] and not current['history']


def test_limits_prefer_untested_cases_and_never_confirm_absent_evidence(repo):
    for i in range(3):
        file = f'file{i}.py'
        (repo / file).write_text('def x(: break')
        feedback.report('sample', 'review_diff', 'parse_error', 'Bad syntax', file=file, symbol=file)
    first = replay.verify(limit=2)
    second = replay.verify(limit=1)
    assert first['remaining'] == 1
    assert first['confirmed'] == 2 and second['confirmed'] == 1
    assert second['results'][0]['id'] not in {row['id'] for row in first['results']}
    with pytest.raises(ValueError, match='limit'):
        replay.verify(limit=0)
