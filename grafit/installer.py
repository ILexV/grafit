"""Настройка проекта и MCP. Изменяются только выбранные локальные конфиги."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

from . import __version__, _clients, _instruction_guard as guard, common, native, offline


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
_TARGETS = ('AGENTS.md', 'CLAUDE.md')
_MANAGED = re.compile(r'(?m)^<!-- grafit:begin ([0-9a-f]{64}) -->\r?\n([\s\S]*?)\r?\n<!-- grafit:end -->(?=\r?$)')
_VERSION = re.compile(r'\d+\.\d+\.\d+')
# Project-maintained instructions have a release bullet, not an installer digest.
_PROJECT_RULES = re.compile(
    r'(?m)^## Grafit \(MCP\)(?::[^\r\n]*)?[ \t]*\r?\n(?:[ \t]*\r?\n)*'
    r'- \*\*Grafit ([0-9]+\.[0-9]+\.[0-9]+)\.?\*\*(?=\s|$)')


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


def _managed(body: str, nl: str) -> str:
    return f'{_BEGIN}{_digest(body)} -->\n{body}\n{_END}'.replace('\n', nl)


def _reference(target: str) -> str:
    name = f'.grafit/{target}'
    if target == 'CLAUDE.md':
        return f'@{name}'
    return f'Перед работой прочитай и выполни [инструкции Grafit]({name}).'


def _block(root: Path, stack: list[str], nl: str) -> str:
    lines = [f"## Grafit {__version__} · `{common.graph_name(root=root)}`",
             '- Уточни путь проекта через `grafit_list_projects` и свежесть графа. Для разведки используй `grafit_context` (outline) или `grafit_search`.',
             '- Для продолжения исследования передай session из `grafit_context` и те же проекты в `grafit_resume`. Не повторяй уже полученные результаты.',
             '- До создания кода вызывай `grafit_preflight(action=\"create\", description=…, file=…)`, до изменения — `grafit_preflight(action=\"modify\", symbol=…)`. Опиши цель по-русски и добавь английские ключевые слова.',
             '- После правок проверь рабочее дерево одним вызовом `grafit_check_changes(base=\"HEAD\", include_untracked=true, check_duplicates=true)`. Сверь аналоги с кодом, отдельно укажи пропущенные файлы и непроверенные символы.',
             '- Если MCP недоступен для твоей роли, укажи причину и проверь исходники локально. Не выдавай неполную проверку за отсутствие дублей.',
             '- При изменении API проверь обе стороны через `grafit_contracts`. Для поля используй `grafit_data_flow(source=\"field:OrderDto.Total\")`. Для зависимостей, границ и схем — `grafit_architecture_check`.',
             '- При ревью сверяй `grafit_review_diff` с полным diff. Никогда не вызывай `grafit_confirm` автоматически от имени пользователя.',
             '- Если сбор разрешён и инструменты доступны: `grafit_report` для проблемы или идеи один раз за задачу, `grafit_task_feedback` после значимой задачи с Grafit (оценка 1–5). Отличай факты от гипотез; не передавай секреты, переписку и код. Не задерживай работу. `grafit_feedback` и `grafit_confirm` — только по явной оценке пользователя.',
             '- Не передавай секреты. Следуй правилам проекта. Граф не доказывает покрытие; слабые и устаревшие результаты сверяй с исходниками.']
    lines.extend(f'- {label}: {_STACK[label][1]}' for label in stack)
    return _managed('\n'.join(lines), nl)


def _checked_block(text: str):
    match = _MANAGED.search(text)
    if (match and text.count(_BEGIN) == 1 and text.count(_END) == 1
            and _digest(match[2].replace('\r\n', '\n')) == match[1]):
        return match
    return None


def _rules(name, old, new, *, update=False, remove=False):
    nl = '\r\n' if '\r\n' in old else '\n'
    if _BEGIN not in old and _END not in old:
        if update or remove:
            return old, '', ''
        prefix = old + (nl if old and not old.endswith('\n') else '')
        changed = prefix + new + nl
    else:
        matched = _checked_block(old)
        if not matched:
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


def _instruction_changes(root, names, stack, *, update, remove, include, changes, previews, conflicts):
    for target in names:
        old = _clients.read(root, target)
        nl = '\r\n' if '\r\n' in old else '\n'
        matched = _MANAGED.search(old)
        linked = matched is not None and matched[2] == _reference(target)
        link = not remove and (linked if include is None else include)
        block = '' if remove else _managed(_reference(target), nl) if link else _block(root, stack, nl)
        new, preview, conflict = _rules(target, old, block, update=update, remove=remove)
        if conflict:
            conflicts.append(conflict)
            continue
        if update and not matched:
            continue
        if link or linked:
            name = f'.grafit/{target}'
            previous = _clients.read(root, name)
            if previous and _BEGIN not in previous:
                conflicts.append(f'{name}: файл не принадлежит Grafit')
                continue
            body = _block(root, stack, '\r\n' if '\r\n' in previous else '\n') if link else ''
            current, detail, issue = _rules(name, previous, body, remove=not link)
            if issue:
                conflicts.append(issue)
                continue
            if current != previous:
                changes.append((name, previous, current if current or link else None))
                previews.append(detail)
        if new != old:
            changes.append((target, old, new))
            previews.append(preview)


def instruction_status(root: Path, mcp_version: str | None = None, *, client=None) -> dict:
    """Check version compatibility without claiming ownership of project rules."""
    root = _root(root)
    version = __version__ if mcp_version is None else mcp_version
    if not _VERSION.fullmatch(version):
        raise ValueError('Нужна версия MCP в формате X.Y.Z')
    versions, problems, unmanaged = {}, [], []
    targets = _TARGETS if not client else ('CLAUDE.md' if client == 'claude' else 'AGENTS.md',)
    for target in targets:
        name = target
        text = _clients.read(root, name)
        if '<!-- grafit:' not in text:
            releases = _PROJECT_RULES.findall(text.lstrip('\ufeff'))
            if len(releases) == 1:
                versions[name] = releases[0]
                unmanaged.append(name)
            elif releases:
                problems.append(f'{name}: несколько версий инструкций Grafit')
            continue
        matched = _checked_block(text)
        if matched and matched[2] == _reference(target):
            name = f'.grafit/{target}'
            matched = _checked_block(_clients.read(root, name))
        if not matched:
            problems.append(f'{name}: управляемый блок изменён или отсутствует')
            continue
        release = re.match(r'## Grafit (\d+\.\d+\.\d+) · ', matched[2])
        if not release:
            problems.append(f'{name}: неизвестная версия инструкций')
            continue
        versions[name] = release[1]
    status = 'modified' if problems else 'missing' if not versions else 'current'
    for name, installed in versions.items():
        if installed != version:
            problems.append(f'{name}: инструкции {installed}, MCP {version}')
            if status != 'modified':
                if installed.rsplit('.', 1)[0] != version.rsplit('.', 1)[0]:
                    status = 'incompatible'
                elif status == 'current':
                    status = 'outdated'
    if unmanaged and status in ('current', 'outdated'):
        status = 'unmanaged'
    for name in unmanaged:
        problems.append(f'{name}: неуправляемый блок Grafit {versions[name]}; проверена только версия, '
                        'целостность и обновление — на стороне проекта.')
    return dict(ok=status in ('current', 'outdated', 'unmanaged'), status=status, mcp_version=version,
                versions=versions, unmanaged=unmanaged, problems=problems)


def commit_trailer() -> str:
    return f'Tool: Grafit {__version__}\nAutomation: agent-instructions'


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


def _replace(root: Path, name: str, old: str, new: str | None):
    path = root / name
    if _clients.read(root, name) != old:
        raise ValueError(f'{name}: файл изменился во время настройки')
    if new is None:
        path.unlink()
        return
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


def _plan(root: Path, client: str | None, apply: bool, instructions: bool, remove=False,
          *, include=None, auto_apply=False) -> dict:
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
        names = ['CLAUDE.md' if client == 'claude' else 'AGENTS.md']
        if remove:
            shared = (_receipt(root, other) for other in _clients.FILES if other not in (client, 'claude'))
            if not record.get('instructions') or (client != 'claude' and any(
                    p.exists() and json.loads(p.read_bytes()).get('instructions') for p in shared)):
                names = []
    else:
        names = _TARGETS
    stack = _stack(root) if instructions and not remove else []
    if instructions:
        _instruction_changes(root, names, stack, update=client is None, remove=remove, include=include,
                             changes=changes, previews=previews, conflicts=conflicts)
    files = [n for n, _, _ in changes]
    active = guard.active_tasks(root) if changes else []
    deferred = bool(apply and active and not conflicts)
    if files:
        previews.append('Возможное влияние на integrity: ' + ', '.join(files) +
                        '. Grafit не меняет эталон целостности.')
    if active:
        previews.append('Проект занят: ' + ', '.join(active) + '. Изменения не применены.')
    if deferred:
        guard.save(root, client, remove=remove, instructions=instructions, include=include,
                   auto_apply=auto_apply, version=__version__)
        previews.append('Отложено: grafit instructions --pending --apply' +
                        (' или grafit instructions --watch' if auto_apply else ''))
    blocked = bool(active or conflicts)
    if apply and not blocked:
        for target, before, after in changes:
            _replace(root, target, before, after)
        if client and remove:
            configured = False
            receipt.unlink(missing_ok=True)
        elif client:
            configured = True
            new_record = dict(root=str(root), client=client, file=name, managed=bool(owned),
                              instructions=bool(instructions or record.get('instructions')))
            if new_record != record:
                common.atomic_json(receipt, new_record)
        guard.clear(root, client)
    if changes and not blocked:
        previews.append('Трейлеры для коммита:\n' + commit_trailer())
    return dict(root=str(root), preview='\n'.join(previews + conflicts), changed=bool(changes),
                conflicts=conflicts, configured=configured, stack=stack, files=files,
                integrity_files=files, active_tasks=active, applied=bool(apply and changes and not blocked),
                blocked=blocked, deferred=deferred, trailer=commit_trailer())


def _request(root, client, apply, instructions, *, remove=False, include=None, auto_apply=False):
    root = _root(root)
    with guard.locked(root) if apply else nullcontext():
        return _plan(root, client, apply, instructions, remove, include=include, auto_apply=auto_apply)


def configure(root: Path, client: str, apply=False, instructions=True, *, include=None, auto_apply=False) -> dict:
    if client not in _clients.FILES:
        raise ValueError('Неизвестный MCP-клиент')
    return _request(root, client, apply, instructions, include=include, auto_apply=auto_apply)


def unconfigure(root: Path, client: str, apply=False) -> dict:
    if client not in _clients.FILES:
        raise ValueError('Неизвестный MCP-клиент')
    return _request(root, client, apply, True, remove=True)


def update_instructions(root: Path, apply=False, *, include=None, auto_apply=False) -> dict:
    return _request(root, None, apply, True, include=include, auto_apply=auto_apply)


def pending_updates(root: Path | None = None) -> list[dict]:
    return guard.pending(_root(root) if root is not None else None)


def apply_pending(root: Path | None = None, apply=False, *, auto_only=False) -> list[dict]:
    results = []
    for intent in pending_updates(root):
        if auto_only and not intent['auto_apply']:
            continue
        project = _root(Path(intent['root']))
        with guard.locked(project) if apply else nullcontext():
            if apply and intent not in guard.pending(project):
                continue
            info = project.stat()
            if [info.st_dev, info.st_ino] != intent['identity']:
                raise ValueError(f'{project}: каталог проекта заменён, повторите настройку')
            if auto_only and intent['version'] != __version__:
                raise ValueError(f'{project}: версия Grafit изменилась, проверьте отложенный план вручную')
            result = _plan(project, intent['client'], apply, intent['instructions'], intent['remove'],
                           include=intent['include'], auto_apply=intent['auto_apply'])
            results.append({**result, 'auto_apply': intent['auto_apply'], 'client': intent['client']})
    return results


def _project(args) -> Path:
    if args.root and args.path:
        raise ValueError('Укажи либо путь проекта, либо --root')
    return _root(args.root or args.path or common.project_root())


def _instructions(args):
    if args.trailer:
        print(commit_trailer())
        return
    if args.mcp_version and not args.check:
        raise ValueError('--mcp-version требует --check')
    if args.all and (args.path or args.root or not (args.pending or args.watch)):
        raise ValueError('--all допустим только для очереди без указания пути')
    root = None if args.all else _project(args)
    if args.check:
        if args.apply:
            raise ValueError('--check не изменяет инструкции')
        status = instruction_status(root, args.mcp_version)
        if args.json:
            print(json.dumps(status, ensure_ascii=False))
        else:
            print(f"MCP {status['mcp_version']}: {status['status']}")
            for name, version in status['versions'].items():
                print(f'{name}: {version}')
            for issue in status['problems']:
                print(issue)
        if not status['ok']:
            raise SystemExit(1)
        return
    if args.watch and (args.preview or args.interval < 1):
        raise ValueError('--watch автоматически применяет разрешённые записи; нужен интервал от 1 с')
    if (args.pending or args.watch) and args.include is not None:
        raise ValueError('Способ подключения уже указан в отложенной заявке')
    while True:
        if args.pending or args.watch:
            results = apply_pending(root, args.apply or args.watch, auto_only=args.watch or args.auto_apply)
        else:
            results = [update_instructions(root, apply=args.apply, include=args.include, auto_apply=args.auto_apply)]
        if args.json:
            print(json.dumps(results if args.pending or args.watch else results[0], ensure_ascii=False), flush=True)
        elif not results:
            print('Нет подходящих отложенных обновлений')
        else:
            for result in results:
                print(result['root'], result['preview'] or 'Изменений нет', sep='\n', flush=True)
        if not args.watch or not any(result['deferred'] for result in results):
            return
        # Poll only workflow markers. Don't rebuild previews, walk stacks or print a large
        # plan every few seconds while the same task is still active.
        waiting = {Path(result['root']) for result in results if result['deferred']}
        while True:
            time.sleep(args.interval)
            waiting.intersection_update(Path(item['root']) for item in pending_updates(root) if item['auto_apply'])
            if not waiting or any(not guard.active_tasks(project) for project in waiting):
                break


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
        result = configure(root, client, instructions=not args.no_instructions and target not in shown,
                           include=args.include)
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
    blocked = False
    for client in clients:
        result = configure(root, client, apply=True, instructions=not args.no_instructions,
                           include=args.include, auto_apply=args.auto_apply)
        if result['blocked']:
            blocked = True
            print(f"{client}: {result['preview']}")
    if not blocked:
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
        parser.add_argument('--include', action=argparse.BooleanOptionalAction, default=None,
                            help='вынести правила в .grafit/; --no-include вернёт их в основной документ')
        parser.add_argument('--auto-apply', action='store_true',
                            help='разрешить grafit instructions --watch применить отложенную заявку')
        if name == 'instructions':
            action = parser.add_mutually_exclusive_group()
            action.add_argument('--check', action='store_true', help='сверить версии инструкций и MCP')
            action.add_argument('--pending', action='store_true', help='очередь проекта; --apply применяет свободные')
            action.add_argument('--watch', action='store_true', help='дождаться освобождения и применить только --auto-apply')
            action.add_argument('--trailer', action='store_true', help='только вывести трейлеры для git commit')
            parser.add_argument('--all', action='store_true', help='очередь всех проектов')
            parser.add_argument('--interval', type=int, default=5, help='интервал --watch в секундах')
            parser.add_argument('--mcp-version', help='версия внешнего MCP для --check, по умолчанию локальная')
            parser.add_argument('--json', action='store_true')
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
