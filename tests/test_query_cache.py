"""Изоляция клиентов, инвалидирование общего кэша и явные оценки без живой БД."""
import json
import os

import pytest

from grafit import common, query_cache, reports, search, sources
from tests.fakes import FakeGraph


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    path = tmp_path / 'state'
    monkeypatch.setattr(common, 'HOME', path)
    monkeypatch.setattr(common, 'META_PATH', path / 'meta.json')
    monkeypatch.delenv('GRAFIT_QUERY_CACHE', raising=False)
    return path


def _graph():
    return FakeGraph([('first', 'prepare()', 'code', 'a.py', 'L2', .13),
                      ('next', 'execute()', 'code', 'b.py', 'L8', .14)],
                     texts={'first': 'def prepare(): return "confidential-body-17"'})


def _lookup(graph, **options):
    return search.search_ex(graph, [.1], 'private-question-42', **{
        'project': 'proj', 'endpoint': ('localhost', 6399),
        'config': {'model': 'local-model', 'is_e5': True},
        'freshness': {'state': 'fresh', 'graph': {'graph_sha': 'v1'}, 'change_sha': 's1'},
        **options})


def test_clients_share_private_results_and_tampering_is_a_miss(home):
    first = _lookup(_graph())
    other = _graph()
    second = _lookup(other)
    assert not other.vec_calls and second == first and second is not first
    assert 'confidential-body-17' in second['rows'][0][6]
    directory = home / 'query-cache'
    assert directory.stat().st_mode & 0o077 == 0
    for path in directory.iterdir():
        assert path.stat().st_mode & 0o077 == 0
        data = path.read_bytes()
        assert b'confidential-body-17' not in data and b'private-question-42' not in data
    entry, = directory.glob('search.*')
    data = entry.read_bytes()
    entry.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    other.texts['first'] = 'live response'
    assert _lookup(other)['rows'][0][6] == 'live response'


@pytest.mark.parametrize('change', [
    {'project': 'elsewhere'}, {'endpoint': ('localhost', 6400)}, {'k': 1}, {'kind': 'prod'},
    {'config': {'model': 'different'}}, {'freshness': {'state': 'unknown'}},
    {'freshness': {'state': 'fresh', 'graph': {'graph_sha': 'v2'}, 'change_sha': 's1'}},
])
def test_cache_does_not_cross_scope_options_or_build(change):
    _lookup(_graph())
    other = _graph()
    other.texts['first'] = 'different graph or options'
    assert _lookup(other, **change)['rows'][0][6] == 'different graph or options'


def test_two_edits_of_same_dirty_file_invalidate_separately(tmp_path):
    root = tmp_path / 'source'
    root.mkdir()
    file = root / 'job.py'
    file.write_text('run(0)')
    snap = sources.capture('proj', root, [])
    snap.save('proj')
    common.save_meta('proj', source_sha=snap.sha, root=str(root))
    for value in ('run(1)', 'run(2)'):
        file.write_text(value)
        graph = _graph()
        graph.texts['first'] = value
        fresh = common.graph_freshness('proj')
        assert _lookup(graph, freshness=fresh)['rows'][0][6] == value
        assert _lookup(_graph(), freshness=fresh)['rows'][0][6] == value


def test_expiry_version_and_disable(home, monkeypatch):
    _lookup(_graph())
    path, = (home / 'query-cache').glob('search.*')
    os.utime(path, (0, 0))
    graph = _graph()
    for value in ('expired', 'upgraded', 'disabled'):
        if value == 'upgraded':
            monkeypatch.setattr(sources, 'INDEX_VERSION', sources.INDEX_VERSION + 1)
        elif value == 'disabled':
            monkeypatch.setenv('GRAFIT_QUERY_CACHE', '0')
        graph.texts['first'] = value
        assert _lookup(graph)['rows'][0][6] == value


def test_large_results_and_symlinks_bypass_cache(home):
    graph = _graph()
    graph.texts['first'] = 'x' * 100_000
    assert len(_lookup(graph)['rows'][0][6]) == 100_000
    directory = home / 'query-cache'
    assert not list(directory.glob('search.*'))
    (directory / 'key').unlink()
    target = home / 'untouched'
    (directory / 'key').symlink_to(target)
    assert _lookup(_graph())['rows'][0][0] == 'first'
    assert not target.exists() and not list(directory.glob('search.*'))


def test_feedback_changes_ranking_once_and_respects_scope(home):
    original = _lookup(_graph())
    assert original['rows'][0][0] == 'first'
    reports.feedback('elsewhere', 'private-question-42', 'next', True)
    reports.feedback('proj', 'another question', 'next', True)
    assert _lookup(_graph()) == original
    for _ in range(3):
        reports.feedback('proj', ' PRIVATE-question-42  ', 'next', True)
    positive = _lookup(_graph())
    assert positive['rows'][0][0] == 'next' and positive['rows'][0][7] == .14
    boost = positive['scores']['next'] - original['scores']['next']
    assert 0 < boost <= .15
    assert any('оценка' in s for s in positive['reasons']['next'])
    assert _lookup(_graph(), hybrid=False)['rows'][0][0] == 'first'
    reports.feedback('proj', 'private-question-42', 'next', False)
    negative = _lookup(_graph())
    assert negative['rows'][0][0] == 'first'
    assert negative['scores']['next'] - original['scores']['next'] == pytest.approx(-boost)
    assert any('оценка' in s and '-' in s for s in negative['reasons']['next'])
    assert b'private-question-42' not in (home / 'feedback.jsonl').read_bytes()


def test_feedback_cannot_beat_exact_name_or_resurrect_filtered_nodes():
    for node in ('next', 'test'):
        reports.feedback('proj', 'prepare', node, True)
    reports.feedback('proj', 'prepare', 'first', False)
    graph = _graph()
    graph.nodes.append(('test', 'prepare()', 'code', 'tests/test_job.py', 'L1', .15))
    result = search.search_ex(graph, [.1], 'prepare', project='proj', kind='prod')
    assert [r[0] for r in result['rows']] == ['first', 'next']
    assert result['quality'] == 'strong'


def test_journal_ignores_invalid_values_partial_lines_and_symlinks(home):
    record = reports.feedback('proj', 'run job', 'next', True)
    path = home / 'feedback.jsonl'
    with path.open('ab') as stream:
        stream.write(json.dumps({**record, 'useful': 'false'}).encode() + b'\n')
        stream.write(b'\xff\n[1]\n{"query_hash":')
    assert query_cache.confirmed('proj', ' RUN   job ') == {'next': True}
    path.rename(home / 'old')
    path.symlink_to(home / 'old')
    assert query_cache.confirmed('proj', 'run job') == {}
