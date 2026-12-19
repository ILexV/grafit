"""Дубли в рабочем дереве и графе. База Git и индекс не изменяются."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import cached_property
import heapq
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
import subprocess
import time

from . import (_similarity, _task_copies, common, contracts, deadline, decls, dupes,
               extractors, query_cache, ranking, review_git, search, signals, sources, telemetry)

_MAX_NEW = 128
_MAX_SYMBOLS = 1024
_MAX_FILES = 512
_MAX_CODE = 4096
_GROUPS = ('duplicates', 'divergent', 'analogues')


@dataclass(eq=False)
class _Symbol:
    project: str
    file: str
    name: str
    line: int
    code: str
    anchor: dict | None = None
    node: str | None = None
    namespace: str = ''

    @cached_property
    def features(self):
        return _similarity.features(self.name, os.path.splitext(self.file)[1].lower(), self.code)

    def location(self):
        return {'project': self.project, 'file': self.file, 'line': self.line, 'symbol': self.name,
                **({'node_id': self.node} if self.node else {})}

    def side(self):
        return self.name, self.file, f'L{self.line}'


def _ranges(a, b):
    """Показываем место расхождения, а не потенциально чувствительные строки."""
    matcher = SequenceMatcher(None, a.code.splitlines(), b.code.splitlines())
    out = []
    for tag, i, j, k, n in matcher.get_opcodes():
        if tag != 'equal':
            out.append({'operation': tag, 'left': {'line': a.line + i, 'count': j - i},
                        'right': {'line': b.line + k, 'count': n - k}})
            if len(out) == 5:
                break
    return out


class _Report:
    def __init__(self, budget, limit, project=None):
        if not 1 <= limit <= 200:
            raise ValueError('limit: 1…200')
        self.started = time.monotonic()
        self.limit = limit
        self.project = project
        self.rows = {group: [] for group in _GROUPS}
        self.counts = dict.fromkeys((*_GROUPS, 'symbols', 'unsupported', 'unchecked'), 0)
        self.data = {'budget_ms': budget, 'partial': False, 'timed_out': False, 'errors': [],
                     'totals': self.counts, 'symbols': [], 'unsupported': [], 'unchecked': [],
                     'scope': 'Гипотезы, не доказательства. AST — Python, для остальных языков — токены. '
                              'Сравнение ограничено началом объявления (до 128 строк, 4096 символов).'}
        self.votes = signals.duplicate_votes(project) if project else {}
        rejected = len(self.votes) - sum(self.votes.values())
        # Псевдовыборка сдерживает влияние первых оценок. Даже 100% отказов не скрывают точную копию.
        self.threshold = .43 + .20 * rejected / (len(self.votes) + 5)
        self.data['calibration'] = {'threshold': round(self.threshold, 4), 'rated': len(self.votes),
                                    'rejected': rejected, 'suppressed': 0}

    def error(self, code):
        self.data['partial'] = True
        if code not in self.data['errors']:
            self.data['errors'].append(code)
        if code == 'timeout':
            self.data['timed_out'] = True

    def add(self, key, value):
        self.counts[key] += 1
        if len(self.data[key]) < self.limit:
            self.data[key].append(value)
        if key != 'symbols':
            self.data['partial'] = True

    def pair(self, a, b, **evidence):
        if (dupes.is_family_pair(a.name, b.name) or dupes.is_noise_label(a.name)
                or dupes.is_noise_label(b.name) or common.is_test_path(a.file) != common.is_test_path(b.file)):
            return
        neighbor = a.project == b.project and (a.file == b.file or
            (bool(a.namespace) and a.namespace == b.namespace) or
            ('/' in a.file and a.file.rpartition('/')[0] == b.file.rpartition('/')[0]))
        result = _similarity.assess(a.features, b.features, threshold=.43,
                                    neighbor=neighbor, **evidence)
        if not result:
            return
        group, info = result
        key = None
        if self.project:
            key = signals.duplicate_key(self.project, a.side(), b.side(), info['jaccard'])
            if self.votes.get(key) is False or (group == 'divergent' and info['score'] < self.threshold
                                                and not self.votes.get(key)):
                self.data['calibration']['suppressed'] += 1
                return
            info['confirmed'] = self.votes.get(key)
        self.counts[group] += 1
        priority = (bool(info.get('confirmed')), info['score'], -self.counts[group])
        heap = self.rows[group]
        if len(heap) < self.limit:
            heapq.heappush(heap, (priority, a, b, info, key))
        elif priority > heap[0][0]:
            heapq.heapreplace(heap, (priority, a, b, info, key))

    def finish(self):
        for group, heap in self.rows.items():
            out = self.data[group] = []
            for _, a, b, info, key in sorted(heap, reverse=True):
                row = {'left': a.location(), 'right': b.location(), **info}
                if group == 'divergent':
                    row['differences'] = _ranges(a, b)
                if key:
                    ticket = signals.duplicate_ticket(self.project, key)
                    if ticket:
                        row['confirmation_id'] = ticket
                out.append(row)
        self.data['truncated'] = [key for key, n in self.counts.items() if n > self.limit]
        self.data['elapsed_ms'] = int(1000 * (time.monotonic() - self.started))
        return self.data


def _visible(sf, patterns):
    return (sf.isprintable() and not common.is_sensitive(sf) and not common.is_ignored(sf, patterns)
            and not any(p in contracts._SKIP or contracts._PRIVATE.search(p) for p in sf.split('/')))


def _definitions(root, project, sf, text, old_names=None):
    lines = text.splitlines()
    cache = {str(root / sf): lines}
    namespace = re.search(r'(?m)^\s*namespace\s+([\w.]+)', text) if sf.endswith('.cs') else None
    if extractors.language(sf):
        items = extractors.symbols(sf, text)
        cache['symbols', sf] = items
        spans = ((s.name, s.line, s.end, s.no_snippet) for s in items)
    else:
        spans = ((n, i, j, False) for n, i, j in decls.spans(decls.declarations(sf, text), lines))
    for name, line, end, protected in spans:
        deadline.remaining()
        anchor = None
        if old_names is not None and name not in old_names:
            anchor = dupes.worktree_text(root, sf, name, cache, line)
        # Контроль конфигураций и SQL — только по очищенной сводке, не по значениям.
        if protected:
            summary = anchor or dupes.worktree_text(root, sf, name, cache, line)
            code = ranking.body_text(name, sf, summary['text']) if summary else ''
        else:
            code = '\n'.join(lines[line - 1:min(end, line + 127)])[:_MAX_CODE]
        yield _Symbol(project, sf, name, line, code, anchor, namespace=namespace[1] if namespace else '')


def _inventory(root, project, base, include_untracked, report, new, existing):
    diff = review_git.compare(root, base, 'worktree', '')
    report.data['base_commit'] = diff.base
    patterns = common.load_ignore_patterns(root)
    wanted = {}
    for sf, status in diff.changes.items():
        deadline.remaining()
        if status == 'D' or (status == '?' and not include_untracked) or not _visible(sf, patterns):
            continue
        if not decls.supported(sf):
            report.add('unsupported', {'file': sf, 'reason': 'unsupported_language'})
            continue
        if sf not in diff.blobs:
            report.add('unchecked', {'file': sf, 'reason': 'not_regular'})
            continue
        if len(wanted) >= _MAX_FILES:
            report.error('file_limit')
            break
        wanted[sf] = diff.blobs[sf][0]
    ids = dict.fromkeys(oid for oid in wanted.values() if oid.strip(b'0'))
    blobs = review_git._read_blobs(root, list(ids), review_git._SCAN_BYTES)
    for sf, oid in wanted.items():
        deadline.remaining()
        text = _task_copies._source(root, sf)
        before = blobs.get(oid) if oid.strip(b'0') else b''
        if text is None or before is None or b'\0' in before:
            report.add('unchecked', {'file': sf, 'reason': 'source_unavailable'})
            continue
        old = {name for name, _ in decls.declarations(sf, before.decode('utf-8-sig', 'replace'))} if before else set()
        found = False
        for item in _definitions(root, project, sf, text.removeprefix('\ufeff'), old):
            found = True
            if item.name in old:
                if len(existing) < _MAX_SYMBOLS:
                    existing.append(item)
                else:
                    report.error('context_limit')
                continue
            report.add('symbols', {**item.location(), 'untracked': diff.changes[sf] == '?'})
            if not item.anchor:
                report.add('unchecked', {**item.location(), 'reason': 'symbol_not_found'})
            elif len(new) >= _MAX_NEW:
                report.add('unchecked', {**item.location(), 'reason': 'symbol_limit'})
            else:
                new.append(item)
        if not found and text.strip():
            report.add('unsupported', {'file': sf, 'reason': 'no_declarations'})
    return diff.changes


def _embedding_inputs(items, is_e5):
    for item in items:
        yield ('passage: ' if is_e5 else '') + item.anchor['text']
        yield ('query: ' if is_e5 else '') + _purpose(item)


def _purpose(item):
    # В отличие от passage — без путей и тела соседней функции.
    terms = [item.name, *ranking._words(item.name), *sorted(item.features.calls)[:12]]
    return ' '.join(dict.fromkeys(terms))[:512]


def _vectors(items, model, cfg):
    texts = list(_embedding_inputs(items, cfg.get('is_e5')))
    unique = list(dict.fromkeys(texts))
    keys = [(cfg, type(model).__name__, getattr(model, 'url', None), text) for text in unique]

    def compute(indices):
        deadline.remaining()
        batch = [unique[i] for i in indices]
        options = {'priority': 'interactive', 'batch_size': len(batch)} if isinstance(model, common.RemoteEmbedder) else {}
        with telemetry.phase('embed'):
            for vector in model.embed(batch, **options):
                deadline.remaining()
                yield vector.tolist() if hasattr(vector, 'tolist') else list(vector)

    result = query_cache.cached_many('change-vectors', keys, compute)
    by_text = dict(zip(unique, result, strict=True))
    return [by_text[t] for t in texts]


def _graph_match(item, graph, vectors, fresh, cfg, endpoint, changed, report):
    """Объединяем кандидатов до фильтрации, но сохраняем первое плечо при таймауте второго."""
    kind = dupes.auto_kind(item.file)
    project = item.project
    candidates = {}
    def similar():
        return dupes.similar_to_text(graph, vectors[0], item.anchor, k=8, kind=kind)

    if fresh.get('change_sha') and fresh.get('graph') and fresh.get('state') != 'unknown':
        key = (endpoint, project, cfg, fresh['graph'], fresh['change_sha'], kind, item.anchor, vectors[0])
        res = query_cache.cached('changes-similar', key, similar)
    else:
        res = similar()
    for row in (*res['candidates'], *res['near']):
        candidates[row[0]] = (row, {'distance': row[6]})
    try:
        deadline.remaining()
        found = search.search_ex(graph, vectors[1], _purpose(item), kind=kind, k=8, project=project,
                                 freshness=fresh, config=cfg, endpoint=endpoint)
        for row in found['rows']:
            _, evidence = candidates.setdefault(row[0], ((*row[:5], row[6]), {}))
            evidence['strong'] = found['qualities'].get(row[0]) == 'strong'
            evidence['semantic'] = 1 - row[7] if row[7] is not None else None
    finally:
        for row, evidence in candidates.values():
            nid, label, _, sf, loc, text = row[:6]
            if (not sf or sf in changed or sf == item.file or common.is_sensitive(sf)
                    or not dupes.is_symbol_node(label, sf) or os.path.isabs(sf)):
                continue
            match = re.match(r'L?(\d{1,10})', str(loc))
            if not match:
                continue
            code = dupes.code_part(label, sf, text)[:_MAX_CODE]
            other = _Symbol(project, sf, label, int(match[1]), code, node=nid)
            report.pair(item, other, **evidence)


def _graph_checks(root, project, endpoint, new, changed, report, checked):
    from redis.exceptions import RedisError, TimeoutError as RedisTimeout
    from . import mcp_server
    cfg = common.load_config()
    if not cfg:
        return 'not_configured'
    stage = 'graph_unavailable'
    try:
        db = common.connect(*endpoint)
        if project not in db.connection.execute_command('GRAPH.LIST'):
            return 'graph_not_loaded'
        graph = db.select_graph(project)
        fresh = common.graph_freshness(project, root)
        meta = fresh.get('graph') or {}
        report.data['graph'] = {'state': fresh.get('state'), 'commit': meta.get('commit')}
        stage = 'incompatible_vectors'
        common.check_vectors(project, cfg, meta)
        deadline.remaining()
        stage = 'embedding_failed'
        model, cfg = mcp_server._configured()
        vectors = _vectors(new, model, cfg)
        stage = 'graph_query_failed'
        for i, item in enumerate(new):
            deadline.remaining()
            _graph_match(item, graph, vectors[2*i:2*i+2], fresh, cfg, endpoint, changed, report)
            checked.add(item)
    except (TimeoutError, RedisTimeout):
        return 'timeout'
    except RedisError:
        return 'graph_unavailable'
    except (OSError, RuntimeError, ValueError):
        return stage
    return None


def check_changes(root, project, *, base='HEAD', include_untracked=True, check_duplicates=True,
                  budget_ms=5000, limit=50, endpoint=None):
    """Новые имена против базы Git, друг друга, прочих объявлений diff и двух индексов."""
    root = Path(root).resolve()
    project = common.graph_name(project, root)
    if endpoint is None:
        endpoint = (os.getenv('GRAFIT_HOST', 'localhost'), int(os.getenv('GRAFIT_PORT', '6399')))
    new, existing, checked = [], [], set()
    with deadline.limit(budget_ms):
        report = _Report(budget_ms, limit, project if check_duplicates else None)
        report.data.update(project=project, base=base, include_untracked=include_untracked,
                           check_duplicates=check_duplicates)
        reason = None
        try:
            changed = _inventory(root, project, base, include_untracked, report, new, existing)
            if check_duplicates and new:
                for i, item in enumerate(new):
                    for j in range(i):
                        deadline.remaining()
                        report.pair(new[j], item)
                for item in new:
                    for other in existing:
                        deadline.remaining()
                        report.pair(item, other)
                deadline.remaining()
                reason = _graph_checks(root, project, endpoint, new, changed, report, checked)
        except TimeoutError:
            reason = 'timeout'
        except review_git.GitError:
            reason = 'git_comparison_failed'
        if reason:
            report.error(reason)
            for item in new:
                if item not in checked:
                    report.add('unchecked', {**item.location(), 'reason': reason, 'scope': 'graph'})
        report.data['graph_checked'] = len(checked)
        return report.finish()


def _project_symbols(project, root, report):
    patterns = common.load_ignore_patterns(root)
    count = files = 0
    try:
        for sf in sources._paths(root, (root / '.git').exists()):
            deadline.remaining()
            if not decls.supported(sf) or not _visible(sf, patterns):
                continue
            if files >= _MAX_FILES:
                report.error('file_limit')
                return
            files += 1
            text = _task_copies._source(root, sf)
            if text is None:
                report.add('unchecked', {'project': project, 'file': sf, 'reason': 'source_unavailable'})
                continue
            for item in _definitions(root, project, sf, text):
                if count >= _MAX_SYMBOLS:
                    report.error('symbol_limit')
                    return
                count += 1
                yield item
    except TimeoutError:
        raise
    except (OSError, subprocess.SubprocessError):
        report.error('project_scan_failed')


def compare_projects(roots: dict[str, Path], *, budget_ms=5000, limit=50):
    """Общее и разошедшееся в явно переданных рабочих деревьях, без требования графа."""
    if not 2 <= len(roots) <= 8:
        raise ValueError('Передай 2…8 именованных проектов')
    roots = {name: Path(root).expanduser().resolve() for name, root in roots.items()}
    if (len(set(roots.values())) != len(roots) or any(not name.strip() or not p.is_dir() or p == p.parent
                                                      for name, p in roots.items())):
        raise ValueError('Нужны разные каталоги проектов и непустые имена')
    with deadline.limit(budget_ms):
        report = _Report(budget_ms, limit)
        report.data['projects'] = dict.fromkeys(roots, 0)
        index = defaultdict(list)
        try:
            streams = [_project_symbols(p, path, report) for p, path in roots.items()]
            for batch in zip_longest(*streams):
                for item in batch:
                    if item is None:
                        continue
                    report.data['projects'][item.project] += 1
                    report.add('symbols', item.location())
                    features = item.features
                    if features.idiom or dupes.is_noise_label(item.name):
                        continue
                    # Сравнить и переименованные копии: индекс по токенам, форме и вызовам.
                    keys = [('name', item.name.casefold())]
                    keys.extend(('call', c) for c in sorted(features.calls)[:8])
                    for kind, terms in [('body', features.tokens), ('shape', features.shape)]:
                        keys.extend((kind, token) for token in heapq.nsmallest(6, terms))
                    candidates = {}
                    for key in keys:
                        bucket = index[key]
                        if len(bucket) < 64 or key[0] == 'name':
                            for other in bucket:
                                if other.project != item.project:
                                    candidates[other] = None
                            bucket.append(item)
                    for other in candidates:
                        deadline.remaining()
                        report.pair(other, item)
        except TimeoutError:
            report.error('timeout')
        return report.finish()


def _run(args):
    if args.cmd == 'compare-projects':
        roots = {}
        for entry in args.roots:
            name, _, path = entry.partition('=')
            if not path or name in roots:
                raise ValueError('Укажи уникальные NAME=PATH')
            roots[name] = path
        data = compare_projects(roots, budget_ms=args.budget_ms, limit=args.limit)
    else:
        root = args.path or (common.load_registry().get(common.graph_name(args.graph)) if args.graph else None)
        root = Path(root).expanduser() if root else common.project_root()
        data = check_changes(root, args.graph, base=args.base, include_untracked=not args.no_untracked,
                             check_duplicates=not args.no_duplicates, budget_ms=args.budget_ms,
                             limit=args.limit, endpoint=(args.host, args.port))
    print(json.dumps(data, ensure_ascii=False))


def register(sub):
    check = sub.add_parser('check-changes', help='новые символы, копии и аналоги по рабочему дереву и графу')
    check.add_argument('path', nargs='?')
    check.add_argument('--graph')
    check.add_argument('--base', default='HEAD')
    check.add_argument('--no-untracked', action='store_true')
    check.add_argument('--no-duplicates', action='store_true')
    compare = sub.add_parser('compare-projects', help='сравнить реализации между рабочими деревьями')
    compare.add_argument('roots', metavar='NAME=PATH', nargs='+')
    for parser in (check, compare):
        parser.add_argument('--budget-ms', type=int, default=5000)
        parser.add_argument('--limit', type=int, default=50)
        parser.set_defaults(fn=_run)
