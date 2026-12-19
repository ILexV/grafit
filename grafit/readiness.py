"""Read-only project preflight and isolated package release gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

from . import common, offline
from ._mcp_probe import call, candidate, probe
from ._readiness_smoke import TOOLS, smoke
from ._role_access import CLIENTS, missing_role_hints, record, role_access, role_summary

__all__ = ['register', 'role_access', 'role_summary', 'smoke']


def _graph_check(root):
    async def check(session, advertised):
        state = dict(status='verified', graph='unverified')
        if not {'grafit_list_projects', 'grafit_status', 'grafit_health'} <= advertised:
            return dict(state, graph='unsupported')
        inventory = await call(session, 'grafit_list_projects', {'output': 'json'})
        if not inventory or 'projects' not in inventory:
            return dict(state, graph='database_unavailable')
        names = [n for n, path in inventory['projects'].items() if path and Path(path).resolve() == root]
        if not names:
            return dict(state, graph='missing')
        if len(names) != 1:
            return dict(state, graph='ambiguous')
        name = names[0]
        status = await call(session, 'grafit_status', {'project': name, 'output': 'json'})
        if not status or status.get('state') == 'unknown':
            return dict(state, graph='metadata_missing')
        meta = status.get('graph', {})
        if not meta.get('root') or Path(meta['root']).resolve() != root:
            return dict(state, graph='root_mismatch')
        state.update(project=name, freshness=status.get('state'), code_changed=len(status.get('code_changed') or []))
        if status.get('state') == 'diverged' or status.get('code_changed') != []:
            return dict(state, graph='stale')
        health = await call(session, 'grafit_health', {'project': name})
        if not health or not health.get('nodes') or health.get('missing_embeddings') or health.get('duplicate_or_missing_ids'):
            return dict(state, graph='incomplete')
        cfg = common.load_config() or {}
        if not cfg.get('model'):
            return dict(state, graph='model_missing')
        try:
            common.check_vectors(name, cfg, meta)
        except ValueError:
            return dict(state, graph='incompatible_vectors')
        url = common.embed_url()
        if url:
            service = common._probe_embed(url, timeout=2)
            if not isinstance(service, dict) or service.get('status') != 'ok' or not service.get('model'):
                return dict(state, graph='embed_unavailable')
            try:
                common.check_vectors(name, cfg, service)
            except ValueError:
                return dict(state, graph='incompatible_service')
            state['embed'] = 'verified'
        else:
            state['embed'] = 'prepared' if offline.prepared_model() == cfg['model'] else 'unverified'
        return dict(state, graph='ready')
    return check


async def _handshake(session, advertised):
    # An initialized transport is not evidence of grants inside a running subagent.
    if 'grafit_status' in advertised:
        status = await call(session, 'grafit_status', {'output': 'json'})
        if not isinstance(status, dict) or 'state' not in status:
            return {'status': 'unverified', 'error': 'status_failed'}
    return {'status': 'verified', 'tools': advertised}


def _client_check(root, invocation, env):
    command, spec = invocation
    path = shutil.which(command)
    if not path:
        return {'status': 'missing', 'error': 'executable_missing'}
    if not Path(path).is_absolute() or Path(path).resolve().is_relative_to(root):
        return {'status': 'unsupported', 'error': 'untrusted_executable'}
    argv = [path, 'mcp'] if command == 'grafit' else [path]
    return probe(root, argv, {**env, 'GRAFIT_TOOLS': spec}, _handshake)


def diagnose(root: Path, *, client=None, role=None, session=None, evidence=None, require=(), host=None, port=None):
    root = root.resolve()
    if not root.is_dir():
        raise ValueError('Нет каталога проекта')
    if (session and not (role and client)) or (evidence and not session):
        raise ValueError('Для диагностики сессии нужны --client, --role и --session')
    if evidence:
        record(root, client, role, session, evidence)
    commands, available_roles = {}, {}
    rows = role_access(root, client, role, session, invocations=commands, available_roles=available_roles)
    hints = []
    if role is not None and not rows:
        hints.extend(missing_role_hints(role, available_roles))
    env = dict(GRAFIT_HOME=str(common.HOME.absolute()), GRAFIT_USAGE_LOG='0', GRAFIT_MCP_REFRESH='0',
               GRAFIT_HOST=os.getenv('GRAFIT_HOST') or host or 'localhost',
               GRAFIT_PORT=os.getenv('GRAFIT_PORT') or str(port or 6399), GRAFIT_TOOLS='all')
    graph = probe(root, candidate('mcp_server'), env, _graph_check(root), timeout=30)
    from . import installer
    try:
        rules = installer.instruction_status(root, client=client)
    except (ValueError, OSError):
        rules = dict(status='unsupported', ok=False, problems=['Невозможно безопасно прочитать инструкции.'])
    hints.extend(rules['problems'])
    if rules['status'] == 'missing':
        target = 'CLAUDE.md' if client == 'claude' else 'AGENTS.md' if client else 'CLAUDE.md или AGENTS.md'
        hints.append(f'Не найден блок Grafit с версией в {target}. Предпросмотр: '
                     f'grafit setup --client {client or "<клиент>"} --preview')
    elif rules['status'] in ('modified', 'incompatible', 'outdated'):
        hints.append('Сверь версии: grafit instructions --check. Не обновляй инструкции при активных задачах.')
    if graph.get('graph') == 'missing':
        hints.append('Нет графа для этого корня. Сверь путь в grafit list и укажи каталог: grafit readiness <путь>.')
    checks = {}
    selected = []
    for row in rows:
        invocation = commands.get(row['client'])
        if invocation and invocation not in checks:
            checks[invocation] = _client_check(root, invocation, env)
        result = checks.get(invocation, {'status': row['config']})
        row['handshake'] = result['status']
        if result.get('error'):
            row['error'] = result['error']
        for name, tool in row['tools'].items():
            if row['handshake'] == 'verified':
                tool['server'] = 'available' if name in result['tools'] else 'missing'
            else:
                tool['server'] = row['handshake']
            if tool['access'] != 'allowed':
                tool['effective'] = tool['access']
            elif tool['server'] != 'available':
                tool.update(effective=tool['server'], reason=result.get('error', 'not_advertised'))
            elif session:
                tool.update(effective=tool['runtime'], reason='session_' + tool['runtime'])
            else:
                tool.update(effective='allowed', reason='policy_and_handshake')
        granted = {n for n, item in row['tools'].items() if item['effective'] in ('allowed', 'verified')}
        row['ok'] = bool(granted) and set(require) <= granted
        if client or role or row['config'] != 'missing' or row['role'] != 'default':
            selected.append(row['ok'])
    ok = (bool(selected) and all(selected) and graph.get('graph') == 'ready'
          and graph.get('embed') != 'unverified' and rules['ok'])
    return dict(ok=ok, scope='session' if session else 'project', mcp=graph, instructions=rules['status'],
                instruction_details=rules, roles=rows, available_roles=available_roles, hints=hints,
                error=None if selected else 'role_or_client_missing')


def _run(args):
    if args.smoke:
        if any((args.client, args.role, args.session, args.evidence, args.require, args.root)):
            raise ValueError('--smoke запускается отдельно, без параметров проекта')
        result = smoke()
    else:
        result = diagnose(args.root or common.project_root(), client=args.client, role=args.role,
                          session=args.session, evidence=args.evidence, require=args.require,
                          host=args.host, port=args.port)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print('READY' if result['ok'] else 'NOT READY', result.get('error') or '')
        if args.smoke:
            for name, status in result['tools'].items():
                print(name, status)
        else:
            print('MCP:', result['mcp'], 'instructions:', result['instructions'])
            for hint in result['hints']:
                print(hint)
            for row in result['roles']:
                print(f"{row['client']}/{row['role']} config={row['config']} handshake={row['handshake']} "
                      f"policy={row['access']} session={row['runtime']} ({row['available']}/{row['total']})")
                if args.role or args.session:
                    for name, item in row['tools'].items():
                        print(f"  {name}: {item['effective']} ({item['reason']}, server={item['server']}, "
                              f"session={item['runtime']})")
    if not result['ok']:
        raise SystemExit(1)


def register(sub):
    parser = sub.add_parser('readiness', help='готовность проекта, прав роли и MCP; --smoke перед обновлением')
    parser.add_argument('root', type=Path, nargs='?')
    parser.add_argument('--client', choices=CLIENTS)
    parser.add_argument('--role', help='имя профиля агента; для основного чата Claude — default, '
                        'для субагента — name из .claude/agents/*.md')
    parser.add_argument('--require', action='append', choices=TOOLS, default=[], help='обязательный инструмент')
    parser.add_argument('--session', help='ID сессии; нужны --client и --role')
    parser.add_argument('--evidence', type=Path, help='JSON экспорта активной сессии: root, client, role, session, '
                        'observed_at (Unix), tools[], denied[], missing[], unsupported[], complete (bool)')
    parser.add_argument('--smoke', action='store_true', help='все инструменты в отдельной БД; нужен native и кэш offline prepare')
    parser.add_argument('--json', action='store_true')
    parser.set_defaults(fn=_run)
