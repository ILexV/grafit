"""Семантика C# без сборки проекта, MSBuild, NuGet, анализаторов и генераторов."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from graphlib import TopologicalSorter, CycleError
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET

from . import common
from .enrich import _read

_MAX_BYTES = 48 << 20
_MAX_FILES = 12000
_MAX_PROJECTS = 256


def _versions(directory: Path):
    if not directory.is_dir():
        return []
    return sorted((p for p in directory.iterdir() if re.fullmatch(r'\d{1,3}\.\d{1,3}\.\d{1,5}', p.name)
                   and p.resolve() == p), key=lambda p: tuple(map(int, p.name.split('.'))), reverse=True)


def _runtime(root: Path):
    """Использовать только штатный хост и компилятор из его установки SDK."""
    executable = shutil.which('dotnet')
    if not executable:
        return None
    dotnet = Path(executable).resolve()
    home = dotnet.parent
    if (dotnet.name != 'dotnet' or dotnet.is_relative_to(root) or home not in {
            Path.home() / '.dotnet', Path('/usr/share/dotnet'), Path('/usr/local/share/dotnet'),
            Path('/usr/lib/dotnet'), Path('/opt/dotnet'), Path('/opt/homebrew/share/dotnet')}):
        return None
    shared = home / 'shared'
    runtimes = _versions(shared / 'Microsoft.NETCore.App')
    for sdk in _versions(home / 'sdk'):
        major = int(sdk.name.split('.')[0])
        if major < 8:
            break
        compiler = sdk / 'Roslyn/bincore'
        libs = [compiler / f'Microsoft.CodeAnalysis{s}.dll' for s in ('', '.CSharp')]
        if not all(p.is_file() and p.resolve().is_relative_to(sdk) for p in
                   [*libs, compiler / 'csc.dll', compiler / 'csc.runtimeconfig.json']):
            continue
        for runtime in runtimes:
            if runtime.name.startswith(f'{major}.'):
                return dotnet, compiler, libs, runtime
    return None


def _analyze(runtime, files, projects, di, set_names):
    dotnet, compiler, libs, framework = runtime
    # Компилируется только поставляемый с grafit файл. Пустой cwd, без DOTNET_STARTUP_HOOKS,
    # LD_PRELOAD, global.json, csc.rsp, NuGet и путей из анализируемого проекта.
    env = {'DOTNET_MULTILEVEL_LOOKUP': '0', 'DOTNET_PROCESSOR_COUNT': '2',
           'DOTNET_GCHeapHardLimit': '60000000', 'DOTNET_EnableDiagnostics': '0'}
    with tempfile.TemporaryDirectory(prefix='grafit-roslyn-', dir='/tmp') as tmp:
        work = Path(tmp)
        for lib in libs:
            (work / lib.name).symlink_to(lib)
        refs = ['System.Private.CoreLib', 'System.Runtime', 'System.Console', 'System.Collections',
                'System.Linq', 'System.Collections.Immutable', 'System.Text.Json', 'System.Memory',
                'System.Text.RegularExpressions', 'netstandard']
        helper = work / 'analyze.dll'
        options = dict(cwd=work, env=env, check=True, stderr=subprocess.DEVNULL)
        subprocess.run([dotnet, 'exec', compiler / 'csc.dll', '-noconfig', '-nostdlib+', '-target:exe',
                        '-optimize+', f'-out:{helper}', *(f'-r:{p}' for p in libs),
                        *(f'-r:{framework / name}.dll' for name in refs), Path(__file__).with_suffix('.cs')],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=20, **options)
        # Передаём только содержимое, а не пути к исходникам или метаданным проекта.
        payload = {'Files': files, 'Projects': projects, 'SetNames': sorted(set_names),
                   'DI': str(di) if di else None}
        result = subprocess.run([dotnet, 'exec', '--runtimeconfig', compiler / 'csc.runtimeconfig.json', helper],
                                input=json.dumps(payload, ensure_ascii=False).encode(),
                                stdout=subprocess.PIPE, timeout=90, **options)
        return json.loads(result.stdout)


@dataclass
class _Scope:
    digest: str = ''
    refs: set[str] = field(default_factory=set)
    implicit: bool = False
    defaults: bool = True
    include: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)


def _project(root, project, patterns):
    """Только статические ProjectReference и параметры SDK, без вычисления MSBuild."""
    scope = _Scope()
    if not project:
        return scope
    path = common.source_path(root, project)
    text = _read(path, 256 << 10) if path and not common.is_ignored(project, patterns) else None
    if not text or '<!DOCTYPE' in text:
        return scope
    scope.digest = hashlib.sha256(text.encode()).hexdigest()
    try:
        xml = ET.fromstring(text)
    except ET.ParseError:
        return scope
    for group in xml:
        if group.get('Condition') or group.tag.rsplit('}', 1)[-1] not in ('PropertyGroup', 'ItemGroup'):
            continue
        for item in group:
            if item.get('Condition'):
                continue
            key = item.tag.rsplit('}', 1)[-1]
            value = (item.text or '').strip().lower()
            if key == 'ImplicitUsings':
                scope.implicit = value in ('enable', 'true')
            elif key in ('EnableDefaultCompileItems', 'EnableDefaultItems') and value == 'false':
                scope.defaults = False
            elif key == 'ProjectReference' and item.get('Include'):
                ref = item.get('Include').replace('\\', '/')
                scope.refs.add(os.path.normpath(str(Path(project).parent / ref)))
            elif key == 'Compile':
                for attr, dest in [('Remove', scope.remove), ('Include', scope.include)]:
                    for raw in item.get(attr, '').split(';'):
                        mask = raw.strip().replace('\\', '/').removeprefix('./')
                        if mask and '$(' not in mask and len(mask) <= 512 and len(dest) < 512:
                            dest.append(mask)
                            if '/**/' in mask:
                                dest.append(mask.replace('/**/', '/'))
    return scope


def _inputs(root, grouped):
    patterns = common.load_ignore_patterns(root)
    paths, files, groups, cache = [], [], defaultdict(list), {}
    total = 0
    data = {}
    for sf in sorted(grouped):
        path = common.source_path(root, sf)
        if not path:
            continue
        rel = path.relative_to(root)
        if ({'bin', 'obj', 'node_modules', 'graphify-out'} & set(rel.parts)
                or common.is_ignored(rel.as_posix(), patterns)):
            continue
        project = ''
        for directory in rel.parents:
            if directory not in cache:
                candidate = min((root / directory).glob('*.csproj'), default=None)
                cache[directory] = candidate.relative_to(root).as_posix() if candidate else ''
            if cache[directory]:
                project = cache[directory]
                break
        if project not in data:
            if len(data) >= _MAX_PROJECTS:
                common.log('Roslyn: достигнут лимит проектов C#.')
                break
            data[project] = _project(root, project, patterns)
        scope = data[project]
        if scope.remove or not scope.defaults:
            local = rel.relative_to(Path(project).parent).as_posix()
            if (common.is_ignored(local, scope.remove) or
                    not scope.defaults and not common.is_ignored(local, scope.include)):
                continue
        text = _read(path)
        if not text:
            continue
        total += len(text.encode())
        if total > _MAX_BYTES or len(files) >= _MAX_FILES:
            common.log('Roslyn: достигнут лимит исходников C#, разобрана только часть файлов.')
            break
        groups[project].append(len(files))
        paths.append(rel.as_posix())
        files.append(text)
    refs = {key: sorted(data[key].refs & groups.keys()) for key in groups}
    try:
        order = list(TopologicalSorter(refs).static_order())
    except CycleError:
        order = list(groups)
    # При цикле не добавляем обратные ссылки. В SDK-проектах ссылки транзитивны.
    ids, closure, projects = {}, {}, []
    for key in order:
        deps = set()
        for ref in refs[key]:
            if ref in ids:
                deps.add(ids[ref])
                deps.update(closure[ref])
        closure[key] = deps
        ids[key] = len(projects)
        projects.append({'Files': groups[key], 'Refs': sorted(deps), 'Implicit': data[key].implicit,
                         'Key': key, 'Config': data[key].digest})
    return paths, files, projects


def _incremental(root, runtime, paths, files, projects):
    """Ключ проекта включает все входы его компиляции, но не соседние приложения."""
    from . import _compiler_cache
    dotnet, compiler, libs, framework = runtime
    asp = framework.parents[1] / 'Microsoft.AspNetCore.App' / framework.name
    di = asp / 'Microsoft.Extensions.DependencyInjection.Abstractions.dll'
    if not di.is_file() or di.resolve() != di:
        di = None
    helper = Path(__file__).with_suffix('.cs')
    tools = _compiler_cache.toolchain(dotnet, compiler / 'csc.dll', compiler / 'csc.runtimeconfig.json',
                                      *libs, framework, *sorted(framework.glob('System.*.dll')),
                                      framework / 'netstandard.dll', *([di] if di else []), helper, Path(__file__))
    snapshots = _compiler_cache.Snapshots(root)
    keys, parts, dirty = [], [], []
    for index, project in enumerate(projects):
        h = hashlib.sha256(tools.encode())
        h.update(json.dumps((project['Key'], project['Config'], project['Implicit'])).encode())
        for ref in project['Refs']:
            h.update(keys[ref])
        for file in project['Files']:
            h.update(paths[file].encode())
            h.update(b'\0')
            h.update(hashlib.sha256(files[file].encode()).digest())
        key = h.digest()
        keys.append(key)
        parts.append(snapshots.get(key))
        if parts[-1] is None:
            dirty.append(index)
    truncated = False
    if dirty:
        # Для изменённых проектов нужны метаданные предков, не повторный обход
        # их методов. Исходники независимых веток не попадают в процесс Roslyn.
        needed = set(dirty)
        for index in dirty:
            needed.update(projects[index]['Refs'])
        selected = {old: new for new, old in enumerate(sorted(needed))}
        scopes, set_names = [], set()
        sources = [None] * len(files)
        for index in selected:
            project = projects[index]
            for file in project['Files']:
                sources[file] = files[file]
            if parts[index] is not None:
                set_names.update(site[-1] for _, site in parts[index]['Conventions'])
            scopes.append({'Files': project['Files'], 'Implicit': project['Implicit'],
                           'Refs': [selected[i] for i in project['Refs']], 'Analyze': parts[index] is None})
        batch = _analyze(runtime, sources, scopes, di, set_names)
        truncated = batch['Truncated']
        for index, part in zip(dirty, batch['Parts'], strict=True):
            # Номера файлов меняются при удалении и переименовании других проектов.
            for node in part['Nodes']:
                node[0] = paths[node[0]]
            for rows in (part['Conventions'], part['Migrations']):
                for row in rows:
                    site = row[1]
                    site[0] = paths[site[0]]
            parts[index] = part
        if not truncated:
            snapshots.store((keys[i], parts[i]) for i in dirty)
    return _assemble(paths, projects, parts, truncated)


def _assemble(paths, projects, parts, truncated):
    """Заново связать локальные графы. Регистрация DI может находиться в потребителе,
    а вызов интерфейса или DbSet — в уже закэшированной библиотеке."""
    files = {rel: i for i, rel in enumerate(paths)}
    nodes, links, ids, tables = [], [], {}, {}
    dispatch, implementations = [], defaultdict(list)
    conventions, migrations, mapped = [], [], set()

    def add(site, prefix=''):
        nonlocal truncated
        rel, first, end, offset, label = site
        label = prefix + label
        key = rel, offset, label
        if key not in ids:
            if len(nodes) >= 80000 or len(label) > 180:
                truncated = True
                return -1
            ids[key] = len(nodes)
            nodes.append((files[rel], first, end, offset, label))
        return ids[key]

    def edge(source, target, relation):
        nonlocal truncated
        if len(links) >= 250000:
            truncated = True
        elif source >= 0 and target >= 0 and source != target:
            links.append((source, target, relation))

    for index, part in enumerate(parts):
        local = [add(node) for node in part['Nodes']]
        for source, target, relation in part['Links']:
            source, target = local[source], local[target]
            edge(source, target, relation)
            if relation in ('ef_table', 'ef_table_inferred') and target >= 0:
                tables[index, nodes[target][-1].removeprefix('Table ')] = target
                mapped.add(source)
        for method, target, contract in part['Implementations']:
            if local[method] >= 0:
                implementations[local[method], contract].append((index, local[target]))
        for owner, method, contract in part['Dispatch']:
            dispatch.append((index, local[owner], local[method], contract))
        for entity, site in part['Conventions']:
            if entity >= 0:
                conventions.append((index, local[entity], site))
        for owner, site, bound in part['Migrations']:
            migrations.append((index, local[owner], site, bound))

    # Контейнеры независимых приложений могут выбирать разные реализации.
    for caller, owner, method, contract in dispatch:
        for index, target in implementations.get((method, contract), ()):
            if caller == index or caller in projects[index]['Refs'] or index in projects[caller]['Refs']:
                edge(owner, target, 'calls_inferred')
    for index, entity, site in conventions:
        if entity < 0 or entity in mapped:
            continue
        key = index, site[-1]
        if key not in tables:
            tables[key] = add(site, 'Table ')
        edge(entity, tables[key], 'ef_table_inferred')
    for index, owner, site, bound in migrations:
        name = site[-1]
        table = tables.get((index, name))
        if table is None:
            candidates = [tables[i, name] for i in projects[index]['Refs'] if (i, name) in tables]
            if len(candidates) == 1:
                table = candidates[0]
            else:
                table = tables[index, name] = add(site, 'Table ')
        edge(owner, table, 'ef_migration' if bound else 'ef_migration_inferred')
    return {'Nodes': nodes, 'Links': links, 'Truncated': truncated}


def _merge(paths, grouped, nodes, links, result):
    existing, owners = defaultdict(list), {}
    for rel in paths:
        for n in grouped[rel]:
            if n['id'].startswith('roslyn:'):
                continue
            label = (n.get('label') or '').lstrip('.')
            if label == Path(rel).name:
                owners[rel] = n
            elif line := re.search(r'\d{1,9}', str(n.get('source_location') or '')):
                existing[rel, int(line[0]), label].append(n['id'])
    seen = {n['id'] for n in nodes}
    edges = {(e['source'], e['target'], e.get('relation')): e for e in links}

    def connect(source, target, relation):
        key = source, target, relation
        if key in edges or source == target:
            return
        if relation == 'calls_roslyn':
            old = edges.pop((source, target, 'calls'), None) or edges.pop((source, target, 'calls_inferred'), None)
            if old:
                old['relation'] = relation
                edges[key] = old
                return
        edge = {'source': source, 'target': target, 'relation': relation}
        edges[key] = edge
        links.append(edge)

    ids = []
    for file, line, end, offset, label in result['Nodes']:
        rel = paths[file]
        ident = f'roslyn:{rel}:{offset}:{label}'
        candidates = existing.get((rel, line, label))
        if candidates and ident not in seen:
            ident = candidates.pop(0)
        if ident not in seen:
            owner = owners.get(rel)
            node = {'id': ident, 'label': label, 'source_file': rel, 'file_type': 'code',
                    'source_location': f'L{line}-L{end}'}
            if owner:
                node['community'] = owner.get('community')
                connect(owner['id'], ident, 'contains')
            nodes.append(node)
            seen.add(ident)
        ids.append(ident)
    for source, target, relation in result['Links']:
        connect(ids[source], ids[target], relation)
    if result['Truncated']:
        common.log('Roslyn: достигнут лимит узлов или связей C#.')


def augment(root: Path, nodes: list, links: list) -> None:
    """Дополнить граф на месте по разрешённым исходникам C#, уже известным graphify."""
    root = root.resolve()
    grouped = defaultdict(list)
    for node in nodes:
        sf = node.get('source_file') or ''
        if sf.lower().endswith('.cs') and not node.get('embedded_language'):
            try:
                grouped[(root / sf).relative_to(root).as_posix()].append(node)
            except ValueError:
                continue
    if not grouped:
        return
    try:
        runtime = _runtime(root)
        if not runtime or Path(__file__).with_suffix('.cs').resolve().is_relative_to(root):
            common.log('Нет доверенного SDK .NET 8+ — сохранены связи C# из graphify.')
            return
        paths, files, projects = _inputs(root, grouped)
        if not files:
            return
        result = _incremental(root, runtime, paths, files, projects)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        common.log('Не удалось выполнить Roslyn — сохранены связи C# из graphify.')
        return
    _merge(paths, grouped, nodes, links, result)
