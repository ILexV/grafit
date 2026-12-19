"""Команды локального разбора замечаний и добровольного обмена сводками."""
from __future__ import annotations

import json
from pathlib import Path

from . import feedback, feedback_export


def _summary(data: dict, markdown: bool = False) -> str:
    lines = ['# Grafit · Обратная связь', ''] if markdown else []
    for key, label in (('reports', 'Сообщений'), ('issues', 'Замечаний'), ('confirmed', 'Подтверждено'),
                       ('fixed', 'Исправлено'), ('regressions', 'Регрессий'), ('tasks', 'Задач'),
                       ('average_usefulness', 'Средняя полезность из 5')):
        value = data[key]
        lines.append(f"- {label}: {value if value is not None else '—'}")
    for key, label in (('by_category', 'Категории'), ('by_status', 'Статусы'), ('by_project', 'Проекты'),
                       ('by_agent', 'Агенты'), ('by_version', 'Версии'), ('implicit', 'Косвенные сигналы (гипотезы)')):
        if data.get(key):
            lines.extend(['', ('## ' if markdown else '') + label])
            lines.extend(f'- {name}: {count}' for name, count in sorted(data[key].items()))
    return '\n'.join(lines)


def _issue(item: dict, details: bool):
    print(f"{item['id']} [{item['priority']}] {item['status']} · {item['tool']} · {item['category']} · "
          f"сообщений: {item['count']}, проектов: {len(item['projects'])}, агентов: {len(item['agents'])}")
    print(' ', item['description'])
    if not details:
        return
    print(f"  {item['first_seen']} — {item['last_seen']} · версии: {', '.join(item['versions'])} · "
          f"серьёзность: {item['severity']}")
    for row in item['examples']:
        location = f" {row['file']}:{row['line']}" if row['file'] else ''
        print(f"  {row['ts']} {row['project']}{location} {row['agent']} {row['version']}: {row['description']}")
        if row['expected']:
            print('    Ожидалось:', row['expected'])
    for row in item['history']:
        print(f"  {row['ts']} {row['project']} {row['version']} → {row['status']}: {row['reason']}")


def _display(action: str, data: dict, details: bool):
    if action == 'summary':
        print(_summary(data))
    elif action == 'verify':
        print(f"Grafit {data['version']} · проверено: {data['checked']}, подтверждено: {data['confirmed']}, "
              f"исправлено: {data['fixed']}, регрессий: {data['regressions']}, "
              f"не проверено: {data['unverified']}, осталось: {data['remaining']}")
        for row in data['results']:
            print(f"{row['id']} {row['project']} {row['previous_status']} → {row['status']}: {row['reason']}")
    elif action in ('status', 'config', 'send'):
        for key, value in data.items():
            print(f'{key}: {value}')
    else:
        print('Всего:', data['total'])
        for item in data['items']:
            if action == 'tasks':
                print(f"{item['ts']} {item['project']} {item['agent']} {item['version']} · "
                      f"{item['task']}: {item['outcome']}, {item['usefulness']}/5")
                for key, label in (('helped_with', 'Помогло'), ('problems', 'Проблемы'),
                                   ('workarounds', 'Обходные пути'), ('suggestions', 'Предложения')):
                    if item[key]:
                        print(f"  {label}: {'; '.join(item[key])}")
            elif action == 'corpus':
                print(f"{item['id']} {item['project']} {item['tool']} {item['category']} {item['status']} "
                      f"{item['version']} · {item['kind']} top-{item['rank']}")
            else:
                _issue(item, details)
        if data.get('next_offset') is not None:
            print('Далее: --offset', data['next_offset'])


def _run(args):
    action = args.feedback_action
    issue_id = getattr(args, 'issue_id', '')
    if action == 'config':
        data = feedback_export.config(args.mode, args.endpoint)
    elif action == 'send':
        data = feedback_export.send()
    elif action == 'status':
        data = feedback.record_check(issue_id, args.project, args.status, args.reason)
    elif action in ('verify', 'corpus'):
        from . import feedback_replay
        if action == 'verify':
            data = feedback_replay.verify(args.project, issue_id, upgrade=args.upgrade, limit=args.limit,
                                          host=args.host, port=args.port)
        else:
            data = feedback_replay.corpus(args.project)
    elif action == 'tasks':
        data = feedback.tasks(args.project, days=args.days, agent=args.agent, version=args.version,
                              limit=args.limit, offset=args.offset)
    else:
        filters = dict(project=args.project, status=args.status, category=args.category, days=args.days,
                       agent=args.agent, version=args.version)
        if action == 'export':
            data = feedback_export.aggregate(**filters)
            text = (json.dumps(data, indent=2, sort_keys=True) if args.format == 'json'
                    else _summary(data, markdown=True))
            if args.output:
                args.output.write_text(text + '\n', encoding='utf-8')
            else:
                print(text)
            return
        if action == 'summary':
            data = feedback.summary(**filters)
        else:
            data = feedback.issues(**filters, limit=args.limit, offset=args.offset, issue_id=issue_id,
                                   backlog=action == 'top')
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        _display(action, data, bool(issue_id))


def register(sub):
    parser = sub.add_parser('feedback', help='замечания агентов, проверка и обезличенная статистика')
    parser.set_defaults(fn=_run)
    commands = parser.add_subparsers(dest='feedback_action', required=True)
    for action, help_text in (
            ('list', 'замечания; укажи ID для примеров и истории'), ('top', 'очередь доработок по приоритету'),
            ('summary', 'локальная сводка'), ('tasks', 'отзывы по завершённым задачам'),
            ('verify', 'перепроверить воспроизводимые замечания'), ('corpus', 'сценарии повторной проверки'),
            ('status', 'вручную выставить статус замечания'), ('export', 'только обезличенные счётчики, без отправки'),
            ('config', 'показать или изменить режим обмена'), ('send', 'отправить изменившуюся сводку в режиме remote')):
        p = commands.add_parser(action, help=help_text, description=help_text, allow_abbrev=False)
        if action != 'export':
            p.add_argument('--json', action='store_true')
        if action not in ('config', 'send'):
            p.add_argument('--project', default='', help='имя графа')
        if action in ('list', 'verify', 'status'):
            p.add_argument('issue_id', metavar='ID', nargs=None if action == 'status' else '?', default='')
        if action in ('list', 'top', 'tasks', 'summary', 'export'):
            p.add_argument('--days', type=int, default=0, help='за последние N дней; 0 — вся история')
            p.add_argument('--agent', default='')
            p.add_argument('--version', default='', help='версия Grafit в отчёте')
            if action != 'tasks':
                p.add_argument('--status', choices=feedback.STATUSES, default='')
                p.add_argument('--category', choices=feedback.CATEGORIES, default='')
        if action in ('list', 'top', 'tasks'):
            p.add_argument('--limit', type=int, default=10 if action == 'top' else 50)
            p.add_argument('--offset', type=int, default=0)
        if action == 'status':
            p.add_argument('status', choices=feedback.STATUSES)
            p.add_argument('--reason', required=True, help='основание решения для истории')
        elif action == 'verify':
            p.add_argument('--upgrade', action='store_true', help='проверка при смене версии')
            p.add_argument('--limit', type=int, default=30)
        elif action == 'export':
            p.add_argument('--format', choices=('markdown', 'json'), default='markdown')
            p.add_argument('-o', '--output', type=Path, help='файл вместо stdout')
        elif action == 'config':
            p.add_argument('--mode', choices=feedback_export.MODES,
                           help='local по умолчанию; export вручную; remote — согласие на автоотправку раз в сутки')
            p.add_argument('--endpoint', default='', help='HTTPS URL без логина, пароля и query; только с --mode remote')
