"""Настройка проекта и MCP. Изменяются только выбранные локальные конфиги."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from . import __version__, _clients, common, native, offline


_STACK = {
    'Python': (('pyproject.toml', 'requirements.txt', '.py'), 'Сверяй импорты, декораторы и фикстуры pytest в исходниках.'),
    '.NET': (('.csproj', '.sln', '.slnx', '.cs'), 'Проверь calls_roslyn, DI, MediatR и соответствие EF-моделей миграциям.'),
    'TypeScript': (('tsconfig.json', '.ts', '.tsx'), 'Для вызовов предпочитай calls_ts, учитывай re-export и границы пакетов.'),
    'JavaScript': (('package.json', '.js', '.jsx', '.mjs'), 'Проверь зависимости пакета, динамические импорты и обработчики событий.'),
    'React': (('.tsx', '.jsx'), 'Проследи props, hooks и обновления состояния; may_rerender — гипотеза.'),
    'SQL': (('.sql',), 'Сверь поля с представлениями, процедурами, триггерами и миграциями.'),
    'Go': (('go.mod', '.go'), 'Проверь неявную реализацию интерфейсов и потребителей пакета.'),
    'Rust': (('cargo.toml', '.rs'), 'Учитывай реализации trait, макросы и условную компиляцию.'),
    'JVM': (('pom.xml', '.java', '.kt', '.gradle', '.gradle.kts'), 'Сверь DI, реализации интерфейсов и границы модулей.'),
}
_BEGIN = '<!-- grafit:begin '
_END = '<!-- grafit:end -->'


def _stack(root: Path) -> list[str]:
    """Не запускаем команды проекта и не читаем исходники или настройки окружения."""
    found = set()
    for i, (directory, dirs, files) in enumerate(os.walk(root)):
        if i == 200:
            break
        depth = len(Path(directory).relative_to(root).parts)
        dirs[:] = [] if depth >= 3 else sorted(
            d for d in dirs if not d.startswith('.') and not common.is_sensitive(d)
            and d not in {'node_modules', 'dist', 'build', 'target', 'vendor', 'bin', 'obj', 'graphify-out'})
        names = [name.lower() for name in files if not common.is_sensitive(name)]
        for label, (patterns, _) in _STACK.items():
            if label not in found and any(name.endswith(patterns) for name in names):
                found.add(label)
    return [label for label in _STACK if label in found]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _block(root: Path, stack: list[str], nl: str) -> str:
    lines = [f"## Grafit {__version__} · `{common.graph_name(root=root)}`",
             '- Уточни путь проекта через `grafit_list_projects` и свежесть графа. Для разведки используй `grafit_context` (outline) или `grafit_search`.',
             '- Для продолжения исследования передай session из `grafit_context` и те же проекты в `grafit_resume`. Не повторяй уже полученные результаты.',
             '- До создания кода вызывай `grafit_preflight(action=\"create\", description=…, file=…)`, до изменения — `grafit_preflight(action=\"modify\", symbol=…)`. После создания проверь `grafit_similar` и `grafit_find_existing`.',
             '- При изменении API проверь обе стороны через `grafit_contracts`. Для поля используй `grafit_data_flow(source=\"field:OrderDto.Total\")`. Для зависимостей, границ и схем — `grafit_architecture_check`.',
             '- При ревью сверяй `grafit_review_diff` с полным diff. Никогда не вызывай `grafit_confirm` автоматически от имени пользователя.',
             '- Не передавай секреты. Следуй правилам проекта. Граф не доказывает покрытие; слабые и устаревшие результаты сверяй с исходниками.']
    lines.extend(f'- {label}: {_STACK[label][1]}' for label in stack)
    body = '\n'.join(lines)
    return f'{_BEGIN}{_digest(body)} -->\n{body}\n{_END}'.replace('\n', nl)


def _rules(name, old, new, *, update=False, remove=False):
    nl = '\r\n' if '\r\n' in old else '\n'
    if _BEGIN not in old and _END not in old:
        if update or remove:
            return old, '', ''
        prefix = old + (nl if old and not old.endswith('\n') else '')
        changed = prefix + new + nl
    else:
        matched = re.search(r'(?m)^<!-- grafit:begin ([0-9a-f]{64}) -->\r?\n([\s\S]*?)\r?\n<!-- grafit:end -->(?=\r?$)', old)
        if (not matched or old.count(_BEGIN) != 1 or old.count(_END) != 1
                or _digest(matched[2].replace('\r\n', '\n')) != matched[1]):
            return old, '', f'{name}: блок Grafit изменён вручную; оставлен без изменений'
        suffix = old[matched.end():]
        if remove:
            suffix = suffix.removeprefix(nl)
        changed = old[:matched.start()] + ('' if remove else new) + suffix
    if changed == old:
        return old, '', ''
    # Даже валидный блок мог быть подложен репозиторием: не выдаём старый текст через API.
    preview = name + '\n' + ('- управляемый блок Grafit\n' if _BEGIN in old else '')
    if not remove:
        preview += '\n'.join('+ ' + line for line in new.splitlines())
    return changed, preview, ''


def _root(path: Path) -> Path:
    root = Path(path).expanduser().resolve(strict=True)
    if (not root.is_dir() or root in (Path(root.anchor), Path.home()) or common.is_sensitive(str(root))):
        raise ValueError('Укажи каталог проекта')
    return root


def _receipt(root: Path, client: str) -> Path:
    return common.HOME / 'clients' / f'{_digest(str(root))}-{client}.json'


def installed_roots() -> list[Path]:
    roots = set()
    for path in (common.HOME / 'clients').glob('*.json'):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = json.loads(path.read_bytes())
            root = _root(data['root'])
            if data['client'] in _clients.FILES and _receipt(root, data['client']) == path:
                roots.add(root)
        except (KeyError, TypeError, ValueError, OSError):
            continue
    return sorted(roots)


def _replace(root: Path, name: str, old: str, new: str):
    path = root / name
    if _clients.read(root, name) != old:
        raise ValueError(f'{name}: файл изменился во время настройки')
    path.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(new.encode('utf-8'))
            out.close()
            if path.exists():
                tmp.chmod(stat.S_IMODE(path.stat().st_mode) & 0o777)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _plan(root: Path, client: str | None, apply: bool, instructions: bool, remove=False) -> dict:
    root = _root(root)
    previews, conflicts, changes = [], [], []
    configured = owned = False
    if client:
        name = _clients.filename(root, client)
        receipt = _receipt(root, client)
        record = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
        owned = record.get('managed') and record.get('file') == name
        old = _clients.read(root, name)
        new, configured, preview, conflict = _clients.change(name, old, client, remove, owned)
        if conflict:
            conflicts.append(conflict)
        if new != old:
            changes.append((name, old, new))
            previews.append(preview)
            owned = True
            if apply:
                configured = not remove
        names = ['CLAUDE.md' if client == 'claude' else 'AGENTS.md']
        if remove:
            shared = (_receipt(root, other) for other in _clients.FILES if other not in (client, 'claude'))
            if not record.get('instructions') or (client != 'claude' and any(
                    p.exists() and json.loads(p.read_bytes()).get('instructions') for p in shared)):
                names = []
    else:
        names = ['AGENTS.md', 'CLAUDE.md']
    stack = _stack(root) if instructions and not remove else []
    if instructions:
        for target in names:
            old = _clients.read(root, target)
            block = _block(root, stack, '\r\n' if '\r\n' in old else '\n') if not remove else ''
            new, preview, conflict = _rules(target, old, block, update=client is None, remove=remove)
            if conflict:
                conflicts.append(conflict)
            if new != old:
                changes.append((target, old, new))
                previews.append(preview)
    if apply:
        for target, before, after in changes:
            _replace(root, target, before, after)
        if client and remove and not conflicts:
            receipt.unlink(missing_ok=True)
        elif client and not remove:
            new_record = dict(root=str(root), client=client, file=name, managed=bool(owned),
                              instructions=bool(instructions or record.get('instructions')))
            if new_record != record:
                common.atomic_json(receipt, new_record)
    return {'preview': '\n'.join(previews + conflicts), 'changed': bool(changes), 'conflicts': conflicts,
            'configured': configured,
            'stack': stack, 'files': [n for n, _, _ in changes]}


def configure(root: Path, client: str, apply=False, instructions=True) -> dict:
    if client not in _clients.FILES:
        raise ValueError('Неизвестный MCP-клиент')
    return _plan(root, client, apply, instructions)


def unconfigure(root: Path, client: str, apply=False) -> dict:
    if client not in _clients.FILES:
        raise ValueError('Неизвестный MCP-клиент')
    return _plan(root, client, apply, True, remove=True)


def update_instructions(root: Path, apply=False) -> dict:
    return _plan(root, None, apply, True)


def _project(args) -> Path:
    if args.root and args.path:
        raise ValueError('Укажи либо путь проекта, либо --root')
    return _root(args.root or args.path or common.project_root())


def _instructions(args):
    result = update_instructions(_project(args), apply=args.apply)
    print(result['preview'] or 'Изменений нет')


def _detect_clients(root):
    found = [name for name in _clients.FILES if (root / _clients.filename(root, name)).is_file()]
    if found:
        return found
    if (root / 'CLAUDE.md').is_file():
        return ['claude']
    return [next((name for name in _clients.FILES if shutil.which(name)), 'codex')]


def _prompt(args, root):
    from . import hardware
    info = hardware.detect()
    print(f"Проект: {root} · CPU: {info['cpu_count']} · GPU: {info['gpu']}")
    clients = ','.join(_detect_clients(root))
    answer = input(f'Клиенты через запятую (claude, omp, opencode, codex) [{clients}]: ') or clients
    args.client = [c.strip().lower() for c in answer.split(',')]
    if not all(c in _clients.FILES for c in args.client):
        raise ValueError('Неизвестный MCP-клиент')
    if not args.backend:
        backend = 'docker' if shutil.which('docker') else 'native'
        args.backend = input(f'Службы (docker, native, existing) [{backend}]: ').strip() or backend
        if args.backend not in ('docker', 'native', 'existing'):
            raise ValueError('Неизвестный режим запуска')
    if args.index is None:
        args.index = input('Проиндексировать проект? [Д/н]: ').lower() not in ('н', 'нет', 'n', 'no')
    if not args.no_instructions:
        args.no_instructions = input('Добавить инструкции агентам? [Д/н]: ').lower() in ('н', 'нет', 'n', 'no')


def _index(root: Path, args):
    from . import refresh
    gj = common.source_path(root, 'graphify-out/graph.json')
    if not gj:
        raise ValueError('Недопустимый путь graphify-out/graph.json')

    def prepare():
        if not gj.exists() and not refresh.graphify_update(root):
            raise RuntimeError('Для построения графа нужен graphify: uv tool install graphifyy')

    refresh.load_coalesced(common.graph_name(root=root), prepare=prepare, project=root, host=args.host,
                           port=args.port, model=args.embed_model, threads=args.threads or 4, batch=args.batch_size)


def _setup(args):
    root = _project(args)
    interactive = args.cmd == 'setup' and not args.client and not args.apply and not args.preview
    if interactive:
        try:
            _prompt(args, root)
        except EOFError:
            raise ValueError('Для неинтерактивной настройки укажи --client') from None
    clients = list(dict.fromkeys(args.client or _detect_clients(root)))
    backend = args.backend or 'existing'
    if args.index is None:
        args.index = args.cmd == 'init' or backend != 'existing'
    if args.index and common.project_root(root) != root:
        raise ValueError('Для индексации укажи корень репозитория')
    print(f'Проект: {root} · службы: {backend} · индексация: {"да" if args.index else "нет"}')
    if args.prepare_offline:
        print('Скачать модель и реранкер, проверить локальную загрузку, включить автономный режим')
    shown = set()
    for client in clients:
        target = 'CLAUDE.md' if client == 'claude' else 'AGENTS.md'
        result = configure(root, client, instructions=not args.no_instructions and target not in shown)
        if result['preview']:
            print(result['preview'])
        shown.add(target)
    if interactive:
        try:
            args.apply = input('Применить эти изменения? [д/Н]: ').lower() in ('д', 'да', 'y', 'yes')
        except EOFError:
            args.apply = False
    if not args.apply:
        print('Предпросмотр. Для применения укажи --apply.')
        return
    if backend != 'existing' and args.host not in ('localhost', '127.0.0.1'):
        raise ValueError('Для локального запуска нужен --host localhost')
    if args.prepare_offline:
        args.embed_model = args.embed_model or offline.default_model()
        offline.prepare(args.embed_model)
    if backend == 'docker':
        from . import cli
        cli._up(args)  # Загрузить образы до запрета сетевых обращений.
    if args.prepare_offline:
        offline.enable()
    if backend == 'native':
        native.start(args)
    elif backend == 'docker' and args.index:
        native.wait_for_services(args.port, None if args.no_embed else (args.embed_model or offline.default_model()))
    if args.index:
        _index(root, args)
    for client in clients:
        configure(root, client, apply=True, instructions=not args.no_instructions)
    print('Настройка завершена. Перезапусти MCP-клиенты; при запросе подтверди доверие к проекту.')


def register(sub):
    native.register(sub)
    offline.register(sub)
    for name, help_text in [('init', 'настроить проект и построить индекс'),
                            ('setup', 'интерактивная настройка или подключение --client'),
                            ('instructions', 'обновить только управляемые блоки инструкций')]:
        parser = sub.add_parser(name, help=help_text)
        parser.add_argument('path', nargs='?', type=Path)
        parser.add_argument('--root', type=Path)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument('--apply', action='store_true', help='применить изменения')
        mode.add_argument('--preview', action='store_true', help='только показать план')
        if name == 'instructions':
            parser.set_defaults(fn=_instructions)
            continue
        parser.add_argument('--client', choices=list(_clients.FILES), action='append',
                            help='можно повторять; без флага setup запускает мастер')
        parser.add_argument('--no-instructions', action='store_true')
        parser.add_argument('--index', action=argparse.BooleanOptionalAction, default=None)
        backend = parser.add_mutually_exclusive_group()
        backend.add_argument('--backend', choices=('existing', 'native', 'docker'))
        backend.add_argument('--no-docker', dest='backend', action='store_const', const='native')
        parser.add_argument('--prepare-offline', action='store_true', help='скачать модели и включить режим без сети')
        native.options(parser)
        parser.set_defaults(fn=_setup)
