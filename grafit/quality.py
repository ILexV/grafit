"""Сравнение моделей на открытых исходниках, без подключения к графу.

Фиксированные пулы объявлений каждого проекта: точный косинус и тот же порядок
после локального реранкера Grafit. HNSW, full-text и связи графа не симулируются.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import common, ranking
from .eval import rank_metrics

CORPUS = Path(__file__).with_name('data') / 'quality.json'
_DECL = {
    'Python': ('.py', r'def (\w+)\('),
    'TypeScript': ('.ts', r'export function (\w+)\b'),
    'C#': ('.cs', r'(?:private|internal|public|protected) [^=(]* (\w+)\('),
    'SQL': ('.sql', r'CREATE VIEW (\w+)(?: WITH \([^)]+\))? AS'),
}


def _read(path):
    if not path.is_file() or path.is_symlink() or common.is_sensitive(str(path.resolve())):
        raise ValueError('Нужен обычный несекретный JSON-файл')
    with path.open('rb') as stream:
        data = stream.read(1_048_577)
    if len(data) > 1_048_576:
        raise ValueError('Размер JSON больше 1 МиБ')
    return json.loads(data)


def load_corpus(languages=(), limit=None):
    """Проверить точные ссылки на исходники, затем ограничить запросы, но не пул ответов."""
    corpus = _read(CORPUS)
    selected = {}
    seen = set()
    for name, project in corpus.items():
        language = project['language']
        suffix, pattern = _DECL[language]
        ids = set()
        for d in project['definitions']:
            sf = d['path']
            key = f"{sf}:{d['name']}"
            match = re.match(pattern, d['source'].lstrip().splitlines()[0])
            if (not match or match[1] != d['name'] or key in ids or d['line'] < 1
                    or not sf.endswith(suffix) or not re.fullmatch('[a-f0-9]{64}', project['files'][sf])):
                raise ValueError(f'Некорректное объявление: {name}/{key}')
            ids.add(key)
        for item in project['queries']:
            q = ' '.join(item['q'].casefold().split())
            if not q or q in seen or item['expect'] not in ids:
                raise ValueError(f'Повтор вопроса или нет определения: {name}/{item["expect"]}')
            seen.add(q)
        if not languages or language in languages:
            if limit is not None:
                project['queries'] = project['queries'][:limit]
            if not project['queries']:
                raise ValueError(f'Нет запросов для проекта {name}')
            selected[name] = project
    if not selected or set(languages) - {p['language'] for p in selected.values()}:
        raise ValueError('Нет проектов для выбранных языков')
    return selected


def _vectors(model, texts, prefix):
    import numpy as np

    vectors = np.asarray(list(model.embed([prefix + t for t in texts], batch_size=16)), dtype=np.float32)
    if vectors.ndim != 2 or len(vectors) != len(texts):
        raise ValueError('Модель вернула неверное число векторов')
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if not np.all(np.isfinite(norms) & (norms > 0)):
        raise ValueError('У модели нулевые или неконечные векторы')
    return vectors / norms


def _project_ranks(project, model, is_e5):
    rows = {}
    for d in project['definitions']:
        sf, label = d['path'], d['name']
        key = f'{sf}:{label}'
        path = sf.replace('/', ' ').replace('.', ' ')
        text = f"{label} | {d['source'].lstrip()} | {path}"
        rows[key] = (key, label, 'code', sf, d['line'], '', text)
    docs = _vectors(model, [r[6] for r in rows.values()], 'passage: ' if is_e5 else '')
    questions = [item['q'] for item in project['queries']]
    queries = _vectors(model, questions, 'query: ' if is_e5 else '')
    keys = list(rows)
    for item, sims in zip(project['queries'], queries @ docs.T):
        target = item['expect']
        order = [keys[i] for i in (-sims).argsort(kind='stable')]
        vector_rank = order.index(target) + 1
        query = ranking.Query(item['q'])
        if query.lexical:
            # Вклад единственного (векторного) пула в RRF, как в search_ex.
            scores = {key: 60 / (60 + i) for i, key in enumerate(order)}
            evidence = {key: query.analyze(row) for key, row in rows.items()}
            query.rerank(evidence, scores, {key: [] for key in order}, {})
            order.sort(key=scores.get, reverse=True)
        yield target, vector_rank, order.index(target) + 1


def evaluate(corpus, model, *, is_e5):
    """Замерить обе выдачи на одних векторах; общий итог взвешен по числу вопросов."""
    ranks = {}
    metrics = {}
    for name, project in corpus.items():
        language = project['language']
        for target, raw, ranked in _project_ranks(project, model, is_e5):
            for mode, rank in (('vector', raw), ('reranked', ranked)):
                bucket = ranks.setdefault(mode, {'all': []})
                bucket['all'].append(rank)
                bucket.setdefault(language, []).append(rank)
            if raw > 5 or ranked > 5:
                metrics.setdefault('misses', []).append({'project': name, 'expect': target,
                                                        'vector': raw, 'reranked': ranked})
    for mode, scopes in ranks.items():
        metrics[mode] = {scope: rank_metrics(values) for scope, values in scopes.items()}
    return metrics


def regressions(report, baseline=None, *, max_drop=0.02, min_recall=0., min_mrr=0.):
    """Порог падения в абсолютных долях, отдельно для каждого языка, режима и модели."""
    if baseline is not None and baseline['corpus_sha256'] != report['corpus_sha256']:
        raise ValueError('В baseline другая выборка или версия исходников')
    failures = []
    for name, model in report['models'].items():
        for mode in ('vector', 'reranked'):
            for scope, metrics in model[mode].items():
                for key, floor in (('recall@5', min_recall), ('mrr@10', min_mrr)):
                    threshold = floor if mode == 'reranked' else 0.
                    if baseline is not None:
                        previous = baseline['models'][name][mode][scope]
                        value = previous[key]
                        if (previous['queries'] != metrics['queries'] or type(value) not in (int, float)
                                or not 0 <= value <= 1):
                            raise ValueError('Некорректные метрики в baseline')
                        threshold = max(threshold, value - max_drop)
                    if metrics[key] + 1e-12 < threshold:
                        failures.append({'model': name, 'mode': mode, 'scope': scope, 'metric': key,
                                         'actual': metrics[key], 'minimum': threshold})
    return failures


def add_parser(subparsers):
    p = subparsers.add_parser('quality', help='сравнить модели на открытых проектах и найти регрессии')
    p.add_argument('--model', action='append', help='имя модели fastembed; можно повторять')
    p.add_argument('--language', action='append', choices=tuple(_DECL), help='язык кода; можно повторять')
    p.add_argument('--limit', type=int, help='первые N вопросов на проект, без сокращения пула ответов')
    p.add_argument('--threads', type=int, default=4)
    p.add_argument('--check', action='store_true', help='только проверить корпус, без моделей и сети')
    p.add_argument('--save', type=Path, help='сохранить JSON-отчёт для последующих сравнений')
    p.add_argument('--baseline', type=Path, help='сравнить с сохранённым отчётом на той же выборке')
    p.add_argument('--max-drop', type=float, default=.02, help='допуск к baseline в долях, по умолчанию 0.02')
    p.add_argument('--min-recall', type=float, default=0., help='минимум recall@5 после реранкера')
    p.add_argument('--min-mrr', type=float, default=0., help='минимум MRR@10 после реранкера')
    p.set_defaults(fn=main)


def main(args):
    """JSON в stdout; коды завершения: 0 — успех, 1 — регрессия, 2 — ошибка входных данных."""
    try:
        if (args.limit is not None and args.limit < 1) or not 1 <= args.threads <= 128:
            raise ValueError('Нужны положительный limit и от 1 до 128 потоков')
        if any(not 0 <= n <= 1 for n in (args.max_drop, args.min_recall, args.min_mrr)):
            raise ValueError('Пороги задаются в долях от 0 до 1')
        if args.check and (args.model or args.save or args.baseline or args.min_recall or args.min_mrr):
            raise ValueError('--check несовместим с замером качества')
        if args.save and (common.is_sensitive(str(args.save.resolve())) or
                          args.baseline and args.save.resolve() == args.baseline.resolve()):
            raise ValueError('Выберите отдельный несекретный файл для отчёта')
        corpus = load_corpus(args.language or (), args.limit)
        digest = hashlib.sha256(json.dumps(corpus, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        report = {'corpus_sha256': digest, 'projects': {
            name: {'language': p['language'], 'queries': len(p['queries']), 'definitions': len(p['definitions'])}
            for name, p in corpus.items()}}
        if args.check:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return
        baseline = _read(args.baseline) if args.baseline else None
        models = args.model or [(common.load_config() or {}).get('model') or common.pick_model()]
        if len(models) > 8 or len(set(models)) != len(models) or not all(m.strip() for m in models):
            raise ValueError('Укажите от одной до восьми различных моделей')
        if baseline is not None and (baseline['corpus_sha256'] != digest or set(models) - baseline['models'].keys()):
            raise ValueError('В baseline другая выборка или нет запрошенной модели')
        report['models'] = {}
        for name in models:
            report['models'][name] = evaluate(corpus, common.make_embedder(name, threads=args.threads),
                                              is_e5='e5' in name.lower())
        report['regressions'] = regressions(report, baseline, max_drop=args.max_drop,
                                            min_recall=args.min_recall, min_mrr=args.min_mrr)
        if args.save:
            common.atomic_json(args.save, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if report['regressions']:
            raise SystemExit(1)
    except (OSError, ValueError, RuntimeError) as exc:
        common.log(f'quality: {exc}')
        raise SystemExit(2) from exc
    except (KeyError, TypeError, AttributeError, IndexError, RecursionError) as exc:
        common.log('quality: неверная структура корпуса или baseline')
        raise SystemExit(2) from exc
