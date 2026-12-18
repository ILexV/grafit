"""Малые воспроизводимые замеры на CPU: без FalkorDB и загрузки моделей."""
import argparse
from collections import Counter
from copy import deepcopy
import json

import numpy as np
import pytest

from grafit import quality
from grafit.eval import rank_metrics


class CharacterCounts:
    """Локальная векторизация по частотам букв с разным числом корзин."""
    def __init__(self, size):
        self.size = size

    def embed(self, texts, batch_size):
        for text in texts:
            yield np.bincount([ord(c) % self.size for c in text.casefold() if c.isalpha()],
                              minlength=self.size)


def invoke(*argv):
    parser = argparse.ArgumentParser()
    quality.add_parser(parser.add_subparsers())
    args = parser.parse_args(['quality', *map(str, argv)])
    args.fn(args)


def test_distributed_queries_link_to_distinct_public_definitions(capsys):
    invoke('--check')
    report = json.loads(capsys.readouterr().out)
    counts = Counter()
    for project in quality.load_corpus().values():
        assert project['repo'].startswith('https://github.com/') and project['revision']
        assert 'copyright' in project['license'].lower()
        targets = {q['expect'] for q in project['queries']}
        assert len(targets) == len(project['queries']) < len(project['definitions'])
        counts[project['language']] += len(targets)
    assert set(counts) == {'C#', 'TypeScript', 'Python', 'SQL'}
    assert 200 <= sum(counts.values()) <= 500
    assert sum(counts.values()) == sum(p['queries'] for p in report['projects'].values())


def test_missing_target_fails_instead_of_shrinking_denominator(tmp_path, monkeypatch):
    corpus = quality.load_corpus(['TypeScript'], 1)
    project = next(iter(corpus.values()))
    project['queries'][0]['expect'] = 'unrelated.ts:' + project['queries'][0]['expect'].split(':')[1]
    path = tmp_path / 'quality.json'
    path.write_text(json.dumps(corpus), encoding='utf-8')
    monkeypatch.setattr(quality, 'CORPUS', path)
    with pytest.raises(SystemExit) as err:
        invoke('--check')
    assert err.value.code == 2


def test_exact_definition_and_cutoffs():
    rows = [{'path': f'{i}.py', 'name': name, 'line': 1, 'source': f'def {name}(): pass'}
            for i, name in enumerate(['unrelated'] * 11 + ['fetchData'])]
    corpus = {'small': {'language': 'Python', 'definitions': rows,
                        'queries': [{'q': 'fetchData', 'expect': '11.py:fetchData'}]}}
    # Одна корзина: равные косинусы, нужное объявление за пределами топ-10.
    result = quality.evaluate(corpus, CharacterCounts(1), is_e5=False)
    assert result['vector']['all']['mrr@10'] == 0
    assert result['reranked']['Python']['mrr@10'] == 1
    assert rank_metrics([5, 6, 10, 11, None])['recall@5'] == .2
    assert rank_metrics([5, 6, 10, 11, None])['mrr@10'] == pytest.approx((1/5 + 1/6 + 1/10) / 5)


def test_two_models_same_pool_baseline_and_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(quality.common, 'make_embedder',
                        lambda name, threads: CharacterCounts({'chars': 128, 'small-e5': 17}[name]))
    options = ['--model', 'chars', '--model', 'small-e5', '--limit', '2']
    path = tmp_path / 'baseline.json'
    invoke(*options, '--save', path)
    report = json.loads(capsys.readouterr().out)
    a, b = (report['models'][name]['vector'] for name in ('chars', 'small-e5'))
    assert a['all']['queries'] == b['all']['queries'] == 8
    assert a != b
    assert all(p['definitions'] > p['queries'] for p in report['projects'].values())
    invoke(*options, '--baseline', path, '--max-drop', 0)
    assert not json.loads(capsys.readouterr().out)['regressions']
    with pytest.raises(SystemExit) as err:
        invoke(*options, '--baseline', path, '--language', 'SQL')
    assert err.value.code == 2
    with pytest.raises(SystemExit) as err:
        invoke(*options, '--min-mrr', 1)
    assert err.value.code == 1
    assert all(f['mode'] == 'reranked' for f in json.loads(capsys.readouterr().out)['regressions'])
    old = deepcopy(report)
    metrics = old['models']['chars']['vector']['SQL']
    metrics['recall@5'] = 1.
    report['models']['chars']['vector']['SQL']['recall@5'] = .98
    assert quality.regressions(report, old, max_drop=.02) == []
    failures = quality.regressions(report, old, max_drop=.01)
    assert [(x['model'], x['scope'], x['metric']) for x in failures] == [('chars', 'SQL', 'recall@5')]
    metrics['recall@5'] = float('nan')
    with pytest.raises(ValueError):
        quality.regressions(report, old)
