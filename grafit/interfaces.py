"""Static interface evidence. Never execute delivery scripts or return config values."""
from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import blake2b
from itertools import combinations
import json
import os
from pathlib import Path
import re

from . import _http_policy, _spa, common, contracts as c


_KEY = r'[A-Za-z_][\w.-]*(?::[\w.-]+)*'
_ASSIGN = re.compile(rf'''^\s*(?:-\s*|export\s+)?["']?({_KEY})["']?\s*(?:=|:(?=\s|$)|$)''')
_VAR = re.compile(r'\$\{?([A-Za-z_]\w*)')
_FUNC = re.compile(r'^\s*(?:function\s+([\w-]+)(?:\s*\(\s*\))?|([\w-]+)\s*\(\s*\))\s*\{')
_DELIVERY = re.compile(r'install|deploy|staging|provision|setup|delivery|bootstrap|stand', re.I)


_LOCAL = {c._host(name) for name in ('localhost', '127.0.0.1', '[::1]')}
_ANY = {c._host(name) for name in ('+', '*', '0.0.0.0')}
_KINDS = {'http_authority_mismatch', 'http_port_mismatch', 'http_method_mismatch', 'http_missing_provider',
          'http_unresolved_path', 'config_missing_key', 'config_unknown_key', 'bash_script_drift', 'bash_function_drift'}


def _compose_ports(text, loc, ports):
    # Only a service identified by the selected project name. Short syntax
    # publishes HOST:CONTAINER; service DNS clients use CONTAINER instead.
    services = service = block = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.partition('#')[0].strip()
        if not line:
            continue
        indent = len(raw) - len(raw.lstrip())
        if services is not None and indent <= services:
            services = service = block = None
        if line == 'services:':
            services = indent
            continue
        if services is None:
            continue
        if service is not None and indent <= service:
            service = block = None
        if line.casefold() == loc.project.casefold() + ':':
            service = indent
            continue
        if service is None:
            continue
        if block is not None and indent <= block and not line.startswith('-'):
            block = None
        if line.startswith(('ports:', 'expose:')):
            block = indent
            line = line.partition(':')[2].strip().strip('[]')
        if block is None:
            continue
        for item in line.split(','):
            match = re.fullmatch(r'(?:(?:(?:127\.0\.0\.1|0\.0\.0\.0):)?(\d{1,5}):)?(\d{1,5})(?:/tcp)?',
                                 item.lstrip('- ').strip("\"' "))
            if match and all(0 < int(n) <= 65535 for n in match.groups() if n):
                address = loc._replace(line=number)
                ports[loc.project, c._host(loc.project)][int(match[2])] = address
                if match[1]:
                    for host in _LOCAL:
                        ports[loc.project, host][int(match[1])] = address


def _http_provider(index, site, source, services, listeners, clients):
    if site.authority:
        host, port = site.authority
        if port is not None and host in listeners:
            candidates = listeners[host].get(port)
        else:
            candidates = services.get(host)
    elif not site.absolute and source.file.endswith('Client.cs'):
        # DataBusQueryClient → data_bus, but never BillingClient → bi.
        # Never override an explicit external URL or a matching local route.
        if c._candidates((index,), site)[1]:
            return None
        stem = Path(source.file).stem
        lower = stem.lower()
        candidates = [provider for prefix, provider in clients
                      if lower.startswith(prefix) and stem[len(prefix):len(prefix) + 1].isupper()]
    else:
        return None
    if not candidates or len(candidates) != 1:
        return None
    provider, = candidates
    if provider is index:
        return None
    _, matches = c._candidates((provider,), site)
    if any(not common.is_test_path(loc.file) for _, loc in matches):
        return provider
    return None


def project_dependencies(roots: dict[str, Path]):
    """Consumer → provider. A matching path, event or type alone cannot identify a project."""
    indexes = [c._index(name, root) for name, root in roots.items()]
    clients = [(index.project.replace('_', ''), index) for index in indexes]
    services = defaultdict(set)
    listeners = defaultdict(lambda: defaultdict(set))
    for index in indexes:
        name = index.project
        aliases = {c._host(alias) for alias in (name, name.replace('_', '-'), roots[name].name)}
        aliases.difference_update(_LOCAL | _ANY)
        for alias in aliases:
            services[alias].add(index)
        for binding, loc in index.targets.get(('binding', '', ''), ()):
            if common.is_test_path(loc.file):
                continue
            host, port = binding.authority
            addresses = _LOCAL | aliases if host in _ANY else _LOCAL if host in _LOCAL else (host,)
            for address in addresses:
                listeners[address][port].add(index)

    for index in indexes:
        # One edge per distinct mapped table, not per occurrence of ToTable.
        for role, table, schema in index.targets:
            if role != 'ef_read':
                continue
            key = schema.lower().replace('_', '')
            owners = [provider for name, provider in clients
                      if name == key and ('ef_table', table, schema) in provider.targets]
            if len(owners) == 1 and owners[0] is not index:
                yield index.project, owners[0].project, 'db'
        for site, source in index.resolved_sources():
            if site.role == 'call' and not common.is_test_path(source.file):
                provider = _http_provider(index, site, source, services, listeners, clients)
                if provider is not None:
                    yield index.project, provider.project, 'http'
            elif site.role in c._BROKERS and site.method != 'message' and not common.is_test_path(source.file):
                # Broker subscriptions consume a publisher, not the other way around.
                relation, matches = c._candidates(indexes, site)
                for consumer in {loc.project for _, loc in matches if not common.is_test_path(loc.file)}:
                    if consumer != index.project:
                        yield consumer, index.project, relation


def _authority_issue(site, matches, ports):
    if not site.authority or site.authority[1] is None:
        return None
    host, port = site.authority
    bindings = {loc.project: ports.get((loc.project, host)) for _, loc in matches}
    if host not in _LOCAL and not any(bindings.values()):
        other = [options[port]._asdict() for (project, name), options in ports.items()
                 if name == host and port in options and project not in bindings]
        if other and all((project, c._host(project)) in ports for project in bindings):
            return {'kind': 'http_authority_mismatch', 'port': port, 'bindings': other[:8],
                    'providers': sorted(bindings)[:8]}
    if any(not options or port in options for options in bindings.values()):
        return None
    expected = [dict(loc._asdict(), port=p) for _, options in sorted(bindings.items())
                for p, loc in sorted(options.items())]
    return {'kind': 'http_port_mismatch', 'port': port, 'bindings': expected[:8]}


def _http(indexes, ports, policies):
    for index in indexes:
        for binding, loc in index.targets.get(('binding', '', ''), ()):
            host, port = binding.authority
            hosts = _LOCAL if host in _LOCAL or host in _ANY else {host}
            for h in hosts:
                ports[index.project, h].setdefault(port, loc)
    verbs = {method for index in indexes for method, _ in index.routes}
    for index in indexes:
        routes = None
        calls = (item for item in index.resolved_sources() if item[0].role == 'call')
        for site, loc in sorted(calls, key=lambda item: item[1]):
            matches = c._candidates(indexes, site)[1]
            unresolved = site.path_expression and not matches
            alternatives = () if unresolved else _http_policy.alternatives(indexes, index, site, loc, matches, verbs)
            if unresolved:
                issue = {'kind': 'http_unresolved_path', 'reason': 'Путь не вычислен'}
            elif matches and not alternatives:
                issue = _authority_issue(site, matches, ports)
                if not issue:
                    continue
            else:
                if not alternatives and _http_policy.excluded(policies[index.project], site, loc):
                    continue
                issue = {'kind': 'http_method_mismatch' if alternatives else 'http_missing_provider',
                         'providers': alternatives}
            if routes is None:
                routes = _spa.Routes(index)
            yield dict(issue, source=loc._asdict(), method=site.method, path=site.name, **routes.describe(loc))


def _settings(text):
    # Strip JSONC comments, keeping quoted strings intact. Only leaf names escape.
    text = re.sub(r'"(?:[^"\\]|\\.)*"|//[^\n]*|/\*[\s\S]*?\*/',
                  lambda m: m[0] if m[0].startswith('"') else ' ', text)
    text = re.sub(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])',
                  lambda m: m[0] if m[0].startswith('"') else '', text)
    pending = [('', json.loads(text.lstrip('\ufeff')))]
    keys = set()
    while pending:
        prefix, node = pending.pop()
        if isinstance(node, (dict, list)):
            for name, child in (node.items() if isinstance(node, dict) else enumerate(node)):
                if re.fullmatch(r'[\w.:-]+', str(name)):
                    pending.append((f'{prefix}:{name}' if prefix else str(name), child))
        elif prefix:
            keys.add(prefix)
    return keys


def _names(text, layer):
    keys, aliases = set(), {}
    environment = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if layer == 'compose':
            indent = len(raw) - len(raw.lstrip())
            if environment is not None and indent <= environment:
                environment = None
            if line.startswith('environment:'):
                environment = indent
                line = line.partition(':')[2].strip().strip('{}[]')
            if environment is None:
                continue
        if layer == 'script':
            keys.update(_VAR.findall(line))
            check = re.match(r'''(?:require|check|validate|ensure|assert)[\w-]*\s+["']?([A-Za-z_]\w*)''', line)
            if check:
                keys.add(check[1])
        for item in line.split(',') if layer == 'compose' else (line,):
            if m := _ASSIGN.match(item):
                keys.add(m[1])
                if layer == 'compose' and (v := _VAR.search(item, m.end())):
                    aliases[v[1].casefold()] = m[1]
    return keys, aliases


def _scripts(text, location, copies):
    # Compare executable lines, retaining only digests and source locations.
    body, functions = [], {}
    function = None
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if m := _FUNC.match(line):
            function = (m[1] or m[2], len(body))
        body.append((i, blake2b(line.encode(), digest_size=16).digest()))
        if function and re.search(r'(?:^|;)\s*}\s*;?\s*(?:#.*)?$', line):
            name, start = function
            functions[name] = start, len(body)
            function = None
    if body:
        scripts = copies[Path(location.file).name]
        scripts.setdefault(location.project, {})[location.file] = location, body, functions


def _drift(copies):
    # Match files before functions. Never guess which of two staging.sh copies moved.
    pairs = []
    for filename, projects in copies.items():
        if len(projects) < 2:
            continue
        priority = 0 if filename.startswith(('provision', 'staging')) else 1 if _DELIVERY.search(filename) else 2
        for a, b in combinations(sorted(projects), 2):
            left, right = projects[a], projects[b]
            common_paths = left.keys() & right.keys()
            for path in common_paths:
                pairs.append((0, priority, filename, left[path], right[path]))
            if not common_paths and len(left) == len(right) == 1:
                pairs.append((1, priority, filename, next(iter(left.values())), next(iter(right.values()))))

    pairs.sort()
    for _, _, filename, (source, left, lf), (target, right, rf) in pairs:
        for name in (None, *sorted(lf.keys() & rf.keys())):
            start, end = lf[name] if name else (0, len(left))
            other, stop = rf[name] if name else (0, len(right))
            size = min(end - start, stop - other)
            i = next((j for j in range(size) if left[start + j][1] != right[other + j][1]), size)
            if i == end - start == stop - other:
                if not name:
                    break  # identical executable lines imply identical functions
                continue
            yield {'kind': 'bash_function_drift' if name else 'bash_script_drift', 'name': name or filename,
                   'source': source._replace(line=left[min(start + i, end - 1)][0])._asdict(),
                   'target': target._replace(line=right[min(other + i, stop - 1)][0])._asdict()}


def _canonical(key):
    return key.replace('__', ':').casefold()


def _config(files, aliases):
    # Prefer a project's own settings; deployment-only repositories can carry
    # compose/templates for a service in another selected tree.
    settings = [(loc, keys) for loc, (layer, keys) in files.items() if layer == 'settings']
    for target, (layer, keys) in sorted(files.items()):
        if layer == 'settings':
            continue
        present = {_canonical(aliases.get((target.project, key.casefold()), key))
                   if layer != 'compose' else _canonical(key) for key in keys}
        sections = {k.partition(':')[0] for k in present if ':' in k}
        expected = {}
        local = [(loc, names) for loc, names in settings if loc.project == target.project]
        for source, names in sorted(local or settings):
            for key in sorted(names):
                canonical = _canonical(key)
                if canonical.startswith('integration:') or canonical.partition(':')[0] in sections or canonical in present:
                    expected.setdefault(canonical, (source, key))
        for canonical, (source, key) in expected.items():
            if canonical not in present:
                yield {'kind': 'config_missing_key', 'key': key, 'layer': layer,
                       'source': source._asdict(), 'target': target._asdict()}
        for key in sorted(keys):
            canonical = _canonical(aliases.get((target.project, key.casefold()), key) if layer != 'compose' else key)
            if layer != 'script' and canonical.startswith('integration:') and canonical not in expected and settings:
                yield {'kind': 'config_unknown_key', 'key': key, 'layer': layer, 'source': target._asdict()}


def _delivery(root, index, files, aliases, copies, ports):
    scan = c._Index(index.project)
    scan.patterns = index.patterns

    def visit(rel, parent, entry):
        name = entry.name.lower()
        if re.fullmatch(r'appsettings(?:\.[\w-]+)*\.json', name):
            layer = 'settings'
        elif re.fullmatch(r'(?:docker-)?compose[\w.-]*\.ya?ml', name):
            layer = 'compose'
        elif name.endswith(('.sh', '.bash')):
            layer = 'script'
        elif name.endswith('.example'):
            layer = 'example'
        else:
            return
        st = entry.stat(follow_symlinks=False)
        scan.watch[root / rel] = c._signature(st)
        text = c._read(root, rel, parent, entry.name, st)
        if text is None:
            scan.errors.add('unreadable_delivery_file')
            return
        loc = c._Location(index.project, rel, 1)
        if layer == 'compose':
            _compose_ports(text, loc, ports)
        if layer == 'script':
            _scripts(text, loc, copies)
            if not _DELIVERY.search(rel):
                return
        if layer == 'settings':
            try:
                files[loc] = layer, _settings(text)
            except (ValueError, RecursionError):
                scan.errors.add('invalid_appsettings')
        else:
            keys, mappings = _names(text, layer)
            aliases.update({(index.project, key): value for key, value in mappings.items()})
            files[loc] = layer, keys

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        c._walk(root, fd, '', scan, visit)
    finally:
        os.close(fd)
    return scan.errors


def _cross_project(row):
    # Отсутствие поставщика — не свидетельство вызова другого проекта.
    source = row['source']['project']
    if 'target' in row:
        return row['target']['project'] != source
    for ref in (*row.get('providers', ()), *row.get('bindings', ())):
        if (ref if isinstance(ref, str) else ref['project']) != source:
            return True
    return False


def audit(roots: dict[str, Path], *, limit=50, offset=0, kinds=None, cross_project_only=False) -> dict:
    if not roots or not 1 <= limit <= 500 or offset < 0:
        raise ValueError('Укажите проекты, limit от 1 до 500 и offset от 0')
    selected = set(kinds or _KINDS)
    if not selected <= _KINDS:
        raise ValueError('Допустимые kinds: ' + ', '.join(sorted(_KINDS)))
    indexes, files, aliases, copies, partial = [], {}, {}, defaultdict(dict), {}
    ports = defaultdict(dict)
    policies = {}
    http = any(kind.startswith('http_') for kind in selected)
    for project, path in sorted(roots.items()):
        root = Path(path).absolute()
        if root == Path(root.anchor) or not common.source_path(root, '.') or common.is_sensitive(str(root)):
            raise ValueError('Недопустимый корень проекта')
        index = c._index(project, root)
        indexes.append(index)
        errors = set(index.errors)
        if http:
            policies[project] = _http_policy.exclusions(root, errors)
        if not index.partial:
            errors.update(_delivery(root, index, files, aliases, copies, ports))
        reasons = [{'code': code} for code in sorted(errors)]
        if index.invalid:
            invalid = defaultdict(list)
            for path in sorted(index.invalid):
                code = 'unbalanced_delimiters' if path in index.files else 'unreadable_source'
                invalid[code].append(path)
            reasons.extend({'code': code, 'count': len(paths), 'files': paths[:8]}
                           for code, paths in sorted(invalid.items()))
        if reasons:
            partial[project] = reasons
    findings, counts = [], Counter()
    total = 0
    for group, rows in (('http', _http(indexes, ports, policies)), ('config', _config(files, aliases)),
                        ('bash', _drift(copies))):
        if not any(kind.startswith(group + '_') for kind in selected):
            continue
        for row in rows:
            if row['kind'] not in selected or (cross_project_only and not _cross_project(row)):
                continue
            if offset <= total < offset + limit:
                findings.append(row)
            total += 1
            counts[row['kind']] += 1
    more = total > offset + limit
    return {'projects': sorted(roots), 'partial': list(partial), 'partial_reasons': partial,
            'inferred': True, 'total': total, 'summary': dict(sorted(counts.items())),
            'offset': offset, 'limit': limit, 'next_offset': offset + limit if more else None,
            'truncated': more, 'findings': findings}


def _run(args):
    roots = {}
    for item in args.roots:
        name, sep, path = item.partition('=')
        if not sep:
            path, name = item, Path(item).absolute().name
        if not name or not path or name in roots:
            raise ValueError('Нужны уникальные проекты [имя=]путь')
        roots[name] = Path(path)
    result = audit(roots, limit=args.limit, offset=args.offset, kinds=args.kinds,
                   cross_project_only=args.cross_project_only)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def register(sub):
    parser = sub.add_parser('interfaces', help='Сверить HTTP, имена настроек и копии Bash между проектами')
    parser.add_argument('roots', nargs='+', metavar='[NAME=]PATH')
    parser.add_argument('--limit', type=int, default=50)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--kind', dest='kinds', action='append', choices=sorted(_KINDS),
                        help='Вид расхождения; можно указать несколько раз')
    parser.add_argument('--cross-project-only', action='store_true',
                        help='Только расхождения со свидетельствами из разных проектов')
    parser.set_defaults(fn=_run)
