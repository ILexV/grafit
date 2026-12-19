"""Проверка рабочего дерева без живой модели и БД."""
import argparse
import json
import subprocess

import pytest

from grafit import changes, common, dupes, mcp_server, signals
from tests.fakes import FakeGraph


BODY = ('def collect_prices(rows):\n'
        '    valid = [r.price for r in rows if r.enabled]\n'
        '    return round(sum(valid), 2)\n')


def git(root, *args):
    subprocess.run(['git', '-c', 'user.name=test', '-c', 'user.email=t@t', '-c', 'core.hooksPath=/dev/null',
                    '-C', str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    home = tmp_path / 'storage'
    monkeypatch.setattr(common, 'HOME', home)
    monkeypatch.setattr(common, 'CONFIG_PATH', home / 'config.json')
    monkeypatch.setattr(common, 'META_PATH', home / 'meta.json')
    monkeypatch.setattr(common, 'REGISTRY_PATH', home / 'registry.json')
    monkeypatch.delenv('GRAFIT_QUERY_CACHE', raising=False)
    monkeypatch.delenv('GRAFIT_USAGE_LOG', raising=False)
    root = tmp_path / 'checkout'
    root.mkdir()
    git(root, 'init', '-q')
    (root / 'store.py').write_text('def old(): return True\n')
    (root / '.graphifyignore').write_text('generated/\n')
    git(root, 'add', '.')
    git(root, 'commit', '-qm', 'base')
    return root


def test_only_new_symbols_in_index_worktree_and_untracked(repo):
    (repo / 'store.py').write_text('def old(): return False\n' + BODY)
    git(repo, 'add', 'store.py')
    (repo / 'store.py').write_text((repo / 'store.py').read_text() + 'def last(): return 4\n')
    (repo / 'другой файл.py').write_text(BODY.replace('collect_prices', 'calculate'))
    (repo / 'sample.xyz').write_text('new language')
    (repo / 'generated').mkdir()
    (repo / 'generated/helper.py').write_text(BODY)
    (repo / 'link.py').symlink_to(repo / 'store.py')
    result = changes.check_changes(repo, 'demo')
    assert {s['symbol'] for s in result['symbols']} == {'last', 'calculate', 'collect_prices'}
    assert result['partial'] and result['errors'] == ['not_configured']
    assert {s['file'] for s in result['unsupported']} == {'sample.xyz'}
    assert {s['file'] for s in result['unchecked']} == {'store.py', 'другой файл.py', 'link.py'}
    pair, = result['duplicates']
    assert pair['signature_match'] and pair['ast'] == 1 and pair['shared_calls'] == ['round', 'sum']
    assert pair['left']['line'] == 2 and pair['right']['line'] == 1
    assert 'r.enabled' not in json.dumps(result)
    inventory = changes.check_changes(repo, 'demo', include_untracked=False, check_duplicates=False)
    assert not inventory['partial'] and inventory['totals']['symbols'] == 2
    assert not inventory['duplicates'] and not inventory['unchecked']


def test_before_first_commit_includes_staged_new_file(repo):
    empty = repo.parent / 'unborn'
    empty.mkdir()
    git(empty, 'init', '-q')
    (empty / 'a.py').write_text(BODY)
    git(empty, 'add', 'a.py')
    (empty / 'b.py').write_text(BODY)
    result = changes.check_changes(empty, 'demo')
    assert {s['file']: s['untracked'] for s in result['symbols']} == {'a.py': False, 'b.py': True}
    assert result['duplicates'][0]['reasons'][:1] == ['literal_body']


def test_explicit_rejection_suppresses_exact_pair_only_in_current_project(repo):
    for name in ('one', 'two'):
        (repo / f'{name}.py').write_text(BODY)
    first = changes.check_changes(repo, 'demo')
    pair, = first['duplicates']
    signals.confirm('demo', pair['confirmation_id'], False)
    again = changes.check_changes(repo, 'demo')
    assert not again['duplicates'] and again['calibration']['suppressed'] == 1
    assert again['calibration']['threshold'] > first['calibration']['threshold']
    assert changes.check_changes(repo, 'unrelated')['duplicates']
    signals.confirm('demo', pair['confirmation_id'], True)
    assert changes.check_changes(repo, 'demo')['duplicates'][0]['confirmed']


def test_short_idioms_and_neighbors_not_copies(repo):
    (repo / 'store.py').write_text('def old(): return True\ndef stub(): return True\n' + BODY +
                                  'def render_prices(rows):\n    emit(list(rows))\n')
    result = changes.check_changes(repo, 'demo')
    assert not result['duplicates'] and not result['analogues'] and not result['divergent']


class _Model:
    def __init__(self):
        self.batches = []

    def embed(self, texts):
        self.batches.append(texts)
        return [[float(t.startswith('query: '))] for t in texts]


class _Graph(FakeGraph):
    def __init__(self):
        super().__init__([('copy', 'old_total()', 'code', 'old.py', 'L3', .03),
                          ('analogue', 'collect_prices()', 'code', 'legacy.py', 'L4', .14)],
                         texts={'copy': BODY.replace('collect_prices', 'old_total'),
                                'analogue': 'def collect_prices(items):\n    return aggregate(items, currency())'})
        self.connection = self
        self.slow = False

    def execute_command(self, cmd):
        return ['demo']

    def select_graph(self, name):
        return self

    def query(self, q, params=None):
        if 'vector.queryNodes' in q:
            if params['q'][0] and self.slow:
                raise TimeoutError
            res = super().query(q, params)
            res.result_set = [row for row in res.result_set if (row[0] == 'analogue') == bool(params['q'][0])]
            return res
        return super().query(q, params)


@pytest.fixture
def graph(repo, monkeypatch):
    graph, model = _Graph(), _Model()
    cfg = {'model': 'test', 'is_e5': True}
    monkeypatch.setattr(common, 'connect', lambda *_: graph)
    monkeypatch.setattr(common, 'load_config', lambda: cfg)
    monkeypatch.setattr(common, 'graph_freshness', lambda *_: {
        'state': 'dirty', 'graph': {'commit': 'graph1'}, 'change_sha': 'worktree1'})
    monkeypatch.setattr(mcp_server, '_configured', lambda: (model, cfg))
    (repo / 'price.py').write_text(BODY)
    return graph, model


def test_single_batch_different_purposes_and_cache_invalidation(repo, graph):
    db, model = graph
    (repo / 'shipping.py').write_text('def ship_packages(items):\n    return dispatch(items, region())\n')
    result = changes.check_changes(repo, 'demo')
    assert not result['partial'] and result['graph_checked'] == 2
    assert len(model.batches) == 1 and len(model.batches[0]) == 4
    assert {t.partition(':')[0] for t in model.batches[0]} == {'query', 'passage'}
    assert result['duplicates'][0]['right']['node_id'] == 'copy'
    assert result['analogues'][0]['right']['node_id'] == 'analogue'
    db.vec_calls.clear()
    again = changes.check_changes(repo, 'demo')
    assert again['graph_checked'] == 2 and not db.vec_calls and len(model.batches) == 1
    (repo / 'price.py').write_text(BODY.replace('round(', 'floor('))
    changes.check_changes(repo, 'demo')
    assert len(model.batches) == 2 and len(model.batches[-1]) == 2
    assert all('ship_packages' not in t for t in model.batches[-1])


def test_partial_timeout_preserves_first_graph_leg_and_local_pairs(repo, graph):
    db, _ = graph
    db.slow = True
    (repo / 'other.py').write_text(BODY)
    result = changes.check_changes(repo, 'demo')
    assert result['timed_out'] and result['partial'] and result['graph_checked'] == 0
    assert len(result['unchecked']) == 2
    assert {row['right'].get('node_id') for row in result['duplicates']} == {None, 'copy'}


def test_file_timeout_shows_completed_items(repo, graph, monkeypatch):
    db, _ = graph
    (repo / 'price.py').write_text(BODY + 'def another(): return True\n')
    original = dupes.similar_to_text
    def interrupt(graph, vec, anchor, **kw):
        if anchor['label'] == 'another':
            raise TimeoutError
        return original(graph, vec, anchor, **kw)
    monkeypatch.setattr(dupes, 'similar_to_text', interrupt)
    lines = dupes.format_similar_file(db, 'demo', repo, 'price.py', lambda _: [[0.], [0.]], base=None)
    text = '\n'.join(lines)
    assert 'частичный ответ' in text and '1 из 2' in text and 'old_total' in text


def test_cross_project_variants_report_changed_lines_and_skip_noise(tmp_path):
    roots = {'billing': tmp_path / 'a', 'reports': tmp_path / 'b'}
    for project, root in roots.items():
        root.mkdir()
        (root / 'prices.py').write_text(BODY.replace(', 2)', ', 3)') if project == 'reports' else BODY)
        (root / 'copy.sh').write_text('check_file() {\n  test -f "$1" || exit 2\n  cat "$1"\n}\n')
        (root / 'blank.py').write_text('def stub(): pass\n')
    result = changes.compare_projects(roots)
    variant, = result['divergent']
    assert variant['left']['project'] != variant['right']['project']
    assert variant['differences'][0]['left'] == {'line': 3, 'count': 1}
    assert [r['left']['symbol'] for r in result['duplicates']] == ['check_file']
    assert 'r.enabled' not in json.dumps(result)
    with pytest.raises(ValueError):
        changes.compare_projects({'same': tmp_path, 'again': tmp_path})


def test_cli_inventory_and_bad_base(repo, capsys):
    parser = argparse.ArgumentParser()
    parser.set_defaults(host='localhost', port=6399)
    changes.register(parser.add_subparsers(dest='cmd'))
    (repo / 'new.sh').write_text('read_args() { echo "$1"; }')
    args = parser.parse_args(['check-changes', str(repo), '--no-duplicates'])
    args.fn(args)
    result = json.loads(capsys.readouterr().out)
    assert result['symbols'][0]['symbol'] == 'read_args'
    assert changes.check_changes(repo, 'demo', base='not-a-ref')['errors'] == ['git_comparison_failed']
    with pytest.raises(ValueError):
        changes.check_changes(repo, 'demo', base='--help')
