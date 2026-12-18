"""Portable Grafit backups. No Redis-wide snapshot, executable deserialization or path extraction."""
from __future__ import annotations

import base64
import json
import os
import struct
import sys
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

from . import common, sources


@contextmanager
def locked(projects, additional=()):
    """Take the same per-project locks as `load` before the registry lock."""
    common.HOME.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        for name in sorted(projects.keys() | set(additional)):
            path = common.HOME / f'load.{common.sanitize(name)}.lock'
            if path.is_symlink() or not common._try_flock(stack.enter_context(path.open('a+'))):
                raise RuntimeError(f'{name}: идёт загрузка или недопустимый замок')
        with common.metadata_lock():
            if common.load_registry() != projects:
                raise RuntimeError('Во время операции изменился реестр')
            yield


def publish(files: dict[Path, dict]) -> None:
    """Keep exact previous bytes (including malformed JSON), roll back partial writes."""
    if not files:
        return
    for path in files:
        if path.is_symlink() or path.exists() and not path.is_file():
            raise ValueError(f'{path.name}: нужен обычный файл')
    recovery = Path(tempfile.mkdtemp(prefix='recovery-', dir=common.HOME))
    common.log(f'Предыдущие файлы: {recovery}')
    written = []
    try:
        for path, data in files.items():
            if path.exists():
                os.link(path, recovery / path.name)
            common.atomic_json(path, data, compact=path.name.startswith('sources.'))
            written.append(path)
    except BaseException:
        for path in reversed(written):
            previous = recovery / path.name
            if previous.exists():
                previous.replace(path)
            else:
                path.unlink()
        raise


def valid_root(value) -> bool:
    return (isinstance(value, str) and '\x00' not in value and Path(value).is_absolute()
            and not common.is_sensitive(value) and Path(value) not in (Path('/'), Path.home()))


def _validate(reg, meta, cfg):
    if not all(isinstance(x, dict) for x in (reg, meta, cfg)):
        raise ValueError('Повреждён формат настроек')
    for name, root in reg.items():
        entry = meta.get(name, {})
        if (name != common.sanitize(name) or not valid_root(root) or not isinstance(entry, dict)
                or entry.get('root', root) != root):
            raise ValueError('Повреждён реестр графов')
        version = entry.get('index_version', 0)
        if type(version) is not int or not 0 <= version <= sources.INDEX_VERSION:
            raise ValueError(f'{name}: несовместимая версия графа')


def live_graphs(db) -> set[str]:
    return {x.decode() if isinstance(x, bytes) else x
            for x in db.connection.execute_command('GRAPH.LIST')}


def check_endpoint(entry: dict, args):
    local = {'localhost', '127.0.0.1', '::1'}
    host = entry.get('db_host', args.host)
    if ((host != args.host and not (host in local and args.host in local))
            or entry.get('db_port', args.port) != args.port):
        raise ValueError('Адрес графа не совпадает с --host/--port')


_NODE = ('MATCH (n:Entity) RETURN n.id,n.label,n.file_type,n.source_file,n.source_location,'
         'n.community,n.community_label,n.text,n.grafit_hash,n.grafit_links,n.embedding ORDER BY id(n)')
_EDGE = 'MATCH (a:Entity)-[r:LINK]->(b:Entity) RETURN a.id,b.id,r.relation,r.weight ORDER BY id(r)'
_KEYS = 'id label ft sf loc comm clabel text digest outgoing'.split()


def _rows(graph, query):
    offset = 0
    while True:
        rows = graph.ro_query(f'{query} SKIP {offset} LIMIT 500').result_set
        if not rows:
            return
        yield from rows
        offset += len(rows)


def _dump_graph(archive, name, graph, entry):
    counts = {}
    dim = entry.get('dim')
    with archive.open(f'graphs/{name}.jsonl', 'w', force_zip64=True) as out:
        for kind, query in (('nodes', _NODE), ('edges', _EDGE)):
            count = 0
            for row in _rows(graph, query):
                if kind == 'nodes':
                    *row, vector = row
                    dim = dim or len(vector)
                    if not 0 < dim <= 65536 or len(vector) != dim:
                        raise ValueError(f'{name}: неверная размерность')
                    row.append(base64.b64encode(struct.pack(f'<{dim}f', *vector)).decode('ascii'))
                out.write(json.dumps(row, ensure_ascii=False, allow_nan=False).encode() + b'\n')
                count += 1
            if count != entry.get(kind, count) or (kind == 'nodes' and not count):
                raise ValueError(f'{name}: {kind} не совпадает с метаданными; grafit repair')
            counts[kind] = count
    return {**counts, 'dim': dim}


def backup(args):
    path = args.archive.expanduser().absolute()
    if common.is_sensitive(str(path)) or path.exists() or path.is_symlink():
        raise ValueError('Укажите новое имя архива вне служебных каталогов')
    reg = common.load_registry()
    with locked(reg), tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        cfg, meta = common.load_config() or {}, common.load_meta()
        _validate(reg, meta, cfg)
        graphs = {}
        with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            if reg and not args.config_only:
                db = common.connect(args.host, args.port)
                live = live_graphs(db)
                for name in reg:
                    if name not in live:
                        raise ValueError(f'{name}: граф недоступен; для одних настроек есть --config-only')
                    entry = meta.get(name, {})
                    check_endpoint(entry, args)
                    graphs[name] = _dump_graph(z, name, db.select_graph(name), entry)
            for name in reg:
                source = sources.manifest_path(name)
                if source.is_file() and not source.is_symlink():
                    z.write(source, source.name)
            z.writestr('grafit.json', json.dumps({'format': 1, 'projects': reg, 'meta': meta,
                                                 'config': cfg, 'graphs': graphs}, ensure_ascii=False))
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, path)  # Atomic, never replaces another backup.
    print(f'{path}: проектов {len(reg)}, графов {len(graphs)}. Архив может содержать фрагменты кода.')


def _read_json(z, name):
    if z.getinfo(name).file_size > 128 << 20:
        raise ValueError(f'{name}: слишком большой файл')
    data = json.loads(z.read(name))
    if not isinstance(data, dict):
        raise ValueError(f'{name}: нужен JSON-объект')
    return data


def _restore_graph(z, db, stage, name, counts, entry):
    from . import index
    nodes, edges, dim = (counts[k] for k in ('nodes', 'edges', 'dim'))
    if (not all(type(n) is int for n in (nodes, edges, dim)) or nodes < 1 or edges < 0
            or not 0 < dim <= 65536 or any(entry.get(k, v) != v for k, v in counts.items())):
        raise ValueError(f'{name}: неверные размеры графа')
    rows, links, vectors = [], [], {}
    with z.open(f'graphs/{name}.jsonl') as src:
        for i in range(nodes + edges):
            row = json.loads(src.readline(8 << 20))
            if (not isinstance(row, list) or len(row) != (11 if i < nodes else 4)
                    or any(isinstance(x, (dict, list)) for x in row)):
                raise ValueError(f'{name}: повреждённая строка графа')
            if i < nodes:
                vector = base64.b64decode(row.pop(), validate=True)
                if len(vector) != dim * 4:
                    raise ValueError(f'{name}: повреждён вектор')
                vectors[i] = (memoryview(vector).cast('f') if sys.byteorder == 'little'
                              else struct.unpack(f'<{dim}f', vector))
                rows.append(dict(zip(_KEYS, row), key=i))
            else:
                links.append(dict(zip(('s', 't', 'rel', 'w'), row)))
        if src.read(1):
            raise ValueError(f'{name}: лишние данные')
    revision = entry.get('graph_revision', '')
    if index._build_graph(db, stage, rows, links, dim, vectors, revision) != (nodes, edges, revision):
        raise ValueError(f'{name}: граф восстановлен не полностью')


def _swap(z, db, graphs, meta, files):
    """Build under private keys first. Never replace unknown keys, even with --apply."""
    live = live_graphs(db)
    stages = {name: 'grafit_restore_' + uuid4().hex for name in graphs}
    previous = {name: stage + '_old' for name, stage in stages.items() if name in live}
    for name in graphs:
        if name not in live and db.connection.exists(name):
            raise ValueError(f'{name}: ключ занят не графом')
    try:
        for name, stage in stages.items():
            _restore_graph(z, db, stage, name, graphs[name], meta[name])
        with db.connection.pipeline() as tx:
            for name, old in previous.items():
                tx.rename(name, old)
            for name, stage in stages.items():
                tx.rename(stage, name)
            tx.execute()
        try:
            publish(files)
        except BaseException:
            with db.connection.pipeline() as tx:
                for name, stage in stages.items():
                    tx.rename(name, stage)
                for name, old in previous.items():
                    tx.rename(old, name)
                tx.execute()
            raise
        if previous:
            db.connection.delete(*previous.values())
    finally:
        db.connection.delete(*stages.values())


def restore(args):
    path = args.archive.expanduser().absolute()
    if common.is_sensitive(str(path)) or path.is_symlink() or not path.is_file():
        raise ValueError('Нужен обычный файл архива Grafit')
    with zipfile.ZipFile(path) as z:
        header = _read_json(z, 'grafit.json')
        if header.get('format') != 1:
            raise ValueError('Несовместимый формат архива Grafit')
        reg, meta, cfg, graphs = (header[k] for k in ('projects', 'meta', 'config', 'graphs'))
        _validate(reg, meta, cfg)
        if not isinstance(graphs, dict) or (graphs and graphs.keys() != reg.keys()):
            raise ValueError('Несовместимый набор графов')
        allowed = {'grafit.json', *(f'graphs/{name}.jsonl' for name in graphs)}
        allowed.update(sources.manifest_path(n).name for n in reg)
        names = set(z.namelist())
        if len(names) != len(z.infolist()) or names - allowed or not all(
                f'graphs/{n}.jsonl' in names for n in graphs):
            raise ValueError('Повреждён состав архива')
        print(f'Настройки и реестр: {len(reg)} проектов; заменить графы: {", ".join(graphs) or "нет"}')
        if not args.apply:
            if z.testzip():
                raise ValueError('Ошибка контрольной суммы архива')
            return
        current = common.load_registry()
        with locked(current, reg):
            for name in reg.keys() & current.keys():
                if reg[name] != current[name]:
                    raise ValueError(f'{name}: уже зарегистрирован другой проект')
            if current.keys() - reg.keys():
                old = common.load_config() or {}
                if any(old.get(k) != cfg.get(k) for k in ('model', 'dim', 'fastembed')):
                    raise ValueError('Настройки несовместимы с другими проектами')
            combined = common.load_meta()
            for name in reg:
                combined[name] = meta.get(name, {})
                if name in graphs:
                    combined[name].update(db_host=args.host, db_port=args.port)
            files = {common.CONFIG_PATH: cfg, common.REGISTRY_PATH: {**current, **reg},
                     common.META_PATH: combined}
            for name in reg:
                source = sources.manifest_path(name)
                if source.name in names:
                    files[source] = _read_json(z, source.name)
            if graphs:
                db = common.connect(args.host, args.port)
                if live_graphs(db) & (graphs.keys() - current.keys()):
                    raise ValueError('Целевой граф не принадлежит текущему реестру')
                _swap(z, db, graphs, combined, files)
            else:
                publish(files)
