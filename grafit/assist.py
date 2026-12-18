"""Выбор проверок и карта изменений. Связь с тестом не равна прохождению сценария."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from . import common, contracts, insights, nav, reports, review_git


def select_tests(targets: dict[str, list[dict]]) -> dict:
    """Для каждого символа допускаем только сильнейший доступный класс связи."""
    candidates = defaultdict(dict)
    gaps = []
    for target, hits in targets.items():
        best = insights._best_tests(hits)
        if not best or best[0]['confidence'] != 'direct':
            gaps.append({'target': target, 'best_evidence': best[0]['confidence'] if best else 'none'})
        for hit in best:
            if hit['confidence'] != best[0]['confidence']:
                break
            candidates[hit['sf']][target] = hit['confidence']
    pending = set(targets)
    chosen = []
    for f in sorted(candidates):
        pending.difference_update(candidates[f])
    # Точное минимальное число файлов на малых задачах; на больших — без экспоненциального роста.
    keys = sorted(targets.keys() - pending)
    exact = not keys or len(keys) <= 14 and len(candidates) * (1 << len(keys)) <= 500_000
    if exact:
        bits = {s: 1 << i for i, s in enumerate(keys)}
        plans = {0: ()}
        for f in sorted(candidates):
            mask = sum(bits[s] for s in candidates[f])
            for before, plan in list(plans.items()):
                after = before | mask
                if after not in plans or len(plans[after]) > len(plan) + 1:
                    plans[after] = (*plan, f)
        chosen = plans[(1 << len(keys)) - 1]
    else:
        remaining = set(keys)
        while remaining:
            f = min(candidates, key=lambda f: (-len(remaining.intersection(candidates[f])), f))
            chosen.append(f)
            remaining.difference_update(candidates[f])
    return {'selected': [{'file': f, 'covers': candidates[f]} for f in chosen],
            'missing_direct_tests': gaps, 'unmatched': sorted(pending), 'minimum': exact,
            'method': 'Покрытие сильнейших связей графа. Нет прямой связи ≠ нет теста.'}


def test_selection(graph, symbols, review=None):
    targets, unresolved, changed = {}, [], []
    if review is not None:
        if 'error' in review:
            return review
        for item in review['files']:
            if common.is_test_path(item['sf']):
                if item['status'] != 'D':
                    changed.append(item['sf'])
                continue
            for change in item['symbols']:
                if not change['ids']:
                    unresolved.append(f"{item['sf']}:{change['label']}")
                for nid in change['ids']:
                    targets.setdefault('@id:' + nid, [])
            if not item['symbols']:
                if item.get('file_id'):
                    targets.setdefault('@id:' + item['file_id'], [])
                else:
                    unresolved.append(item['sf'])
    targets.update((s, []) for s in symbols)
    for symbol in targets:
        node = nav.resolve_node(graph, symbol)
        if not node or node['ambiguous'] or node['match'] != 'exact' or common.is_sensitive(node['sf']):
            unresolved.append(symbol)
            continue
        targets[symbol] = nav.test_hits(graph, node)
    if review is not None:
        deleted = {item['sf'] for item in review['files'] if item['status'] == 'D'}
        for symbol, hits in targets.items():
            targets[symbol] = [hit for hit in hits if hit['sf'] not in deleted]
    plan = select_tests(targets)
    return {**plan, 'changed_tests': changed, 'unresolved': unresolved,
            'next_offset': review.get('next_offset') if review else None}


def coverage_gaps(root: Path, filename: str, review: dict) -> dict:
    """LCOV DA/BRDA: только затронутые строки рабочего дерева, не произвольный путь из SF."""
    path = insights._safe_file(root, filename)
    if not path or not path.is_file() or path.stat().st_size > 64 << 20 or path.stat().st_nlink != 1:
        raise ValueError('Нужен локальный файл LCOV до 64 МиБ')
    files = {f['sf']: f['status'] for f in review['files']
             if f['status'] != 'D' and not common.is_test_path(f['sf'])}
    args = review_git.compare(root, review['base'], 'worktree', '').args
    ranges, observations = {}, {}
    sf = None
    with path.open(encoding='utf-8', errors='replace') as stream:
        for line in stream:
            if line.startswith('SF:'):
                raw = Path(line[3:].strip())
                sf = raw.relative_to(root).as_posix() if raw.is_relative_to(root) else raw.as_posix()
                if sf not in files:
                    sf = None
                elif sf not in ranges:
                    diff = review_git.git(root, *args, '-U0', '--', sf)
                    ranges[sf] = [(int(a), int(a) + int(b or 1) - 1) for _, _, a, b in insights._HUNK.findall(diff)]
                    if not diff and files[sf] in ('A', '?', '??'):
                        ranges[sf] = [(1, 2**31)]
            elif sf and line.startswith(('DA:', 'BRDA:')):
                kind, _, values = line.strip().partition(':')
                parts = values.split(',')
                idx = 1 if kind == 'DA' else 3
                if len(parts) <= idx or not parts[0].isdigit():
                    continue
                number = int(parts[0])
                if not insights._intersects(ranges[sf], number, number):
                    continue
                count = parts[idx]
                if count != '-' and not count.isdigit():
                    continue
                key = (sf, number, ':'.join(parts[1:idx]))
                observations[key] = observations.get(key, False) or count not in ('0', '-')
    missed = [{'file': f, 'line': n, 'branch': b or None} for (f, n, b), hit in observations.items() if not hit]
    return {'missed': missed[:200], 'truncated': len(missed) > 200,
            'observations': len(observations), 'missing_files': sorted(files.keys() - ranges.keys()),
            'scope': 'Изменённые строки и ветки по переданному LCOV. Сверьте версию отчёта.'}


def related_changes(root, files, limit):
    changed = set(files)
    related, unavailable = defaultdict(list), []
    for file in sorted(changed):
        data = insights.history(root, file, 50)
        if 'error' in data:
            unavailable.append(file)
            continue
        for row in data['cochanges']:
            if row['sf'] in changed or row['commits'] < 2:
                continue
            path = common.source_path(root, row['sf'])
            if path and path.is_file():
                related[row['sf']].append({'with': file, 'together': row['commits'], 'sample': len(data['commits'])})
    order = sorted(related, key=lambda f: (-len(related[f]), -sum(r['together'] for r in related[f]), f))
    return {'candidates': [{'file': f, 'evidence': related[f]} for f in order[:limit]],
            'unavailable': unavailable, 'truncated': len(order) > limit,
            'scope': 'До 50 последних коммитов и 50 частых соседей каждого файла. Не требование правки.'}


def conventions(graph, rows, limit):
    """Наблюдаемые соглашения сопоставимых примеров, не универсальные правила проекта."""
    cohort, support = {}, defaultdict(set)
    for row in rows:
        file = row['file']
        if file in cohort or row['changed'] or nav._bare(row['label']) == Path(file).name:
            continue
        neighbors = reports.neighbors(graph, row['node_id'], 40)
        if len(neighbors) == 40:  # отсутствие вызова среди первых 40 не означает отклонение
            continue
        cohort[file] = row
        for edge in neighbors:
            rel = edge['relation']
            if (edge['direction'] != 'out' or rel not in nav.DEPENDENCY_RELS or
                    edge['confidence'] == 'inferred' or common.is_generic(edge['label'])):
                continue
            key = ('calls' if rel in nav.CALL_RELS else rel, edge['label'], edge['file'])
            support[key].add(file)
    rules, violations, score = [], [], defaultdict(int)
    for key, members in sorted(support.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(members) < 2 or len(members) * 3 < len(cohort) * 2:
            continue
        rel, label, target = key
        rules.append({'relation': rel, 'label': label, 'target': target, 'files': sorted(members)})
        for f in members:
            score[f] += 1
        for f in sorted(cohort.keys() - members):
            violations.append({'file': f, 'symbol': cohort[f]['label'], 'missing_rule': len(rules) - 1})
        if len(rules) == limit:
            break
    ranked = sorted(cohort, key=lambda f: -score[f])
    examples = [{**cohort[f], 'shared_rules': score[f]} for f in ranked[:limit]]
    return {'cohort_size': len(cohort), 'conventions': rules, 'inconsistencies': violations[:limit],
            'examples': examples, 'truncated': len(violations) > limit or len(cohort) > limit,
            'scope': 'Сравнение разных файлов выдачи, порог 2/3. Отклонения — кандидаты на проверку.'}


def change_plan(graph, root, rows):
    changes, dependencies, tests = [], defaultdict(set), {}
    for row in rows:
        symbol = '@id:' + row['node_id']
        risk = insights.risk(graph, symbol)
        changes.append({'target': symbol, 'file': row['file'], 'location': row['location'],
                        'label': row['label'], 'changed': row['changed'], 'quality': row['quality'],
                        'risk': risk.get('level', 'unknown'), 'reasons': risk.get('reasons', []),
                        'truncated': risk.get('truncated', False)})
        tests[symbol] = risk.get('tests', [])
        for dep in risk.get('dependents', []):
            dependencies[dep['sf']].add(symbol)
    files = {r['file'] for r in rows}
    links = [edge for edge in contracts.links({rows[0]['project']: root})
             if edge['source']['file'] in files or edge['target']['file'] in files] if rows else []
    return {'inspect': changes, 'contracts': links[:40], 'consumers': [
        {'file': f, 'targets': sorted(dependencies[f])} for f in sorted(dependencies.keys() - files)[:40]],
        'truncated': len(links) > 40 or len(dependencies.keys() - files) > 40,
        'verification': select_tests(tests), 'scope': 'Кандидаты на правку и проверку, не разрешение менять файлы.'}
