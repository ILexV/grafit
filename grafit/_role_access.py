"""Project-local MCP policies. Configuration and a session observation are separate facts."""
from __future__ import annotations

from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import time

from . import _clients, common
from ._readiness_smoke import TOOLS

CLIENTS = ('claude', 'omp', 'opencode')
_PREFIX = {'claude': 'mcp__grafit__', 'omp': 'mcp__', 'opencode': 'grafit_'}
_ID = re.compile(r'[\w.-]{1,128}')
_TTL = 3600


def _mapping(value):
    if not isinstance(value, dict):
        raise ValueError('Expected object')
    return value


def _config(root, file):
    text = _clients.read(root, file)
    return _mapping(_clients._json(text or '{}', file.endswith('jsonc'))[0])


def _profile(root, path):
    import yaml
    text = _clients.read(root, path.relative_to(root).as_posix()).lstrip('\ufeff')
    head = re.split(r'(?m)^---[ \t]*\r?$', text, maxsplit=2)
    if len(head) == 1 or head[0].strip():
        return {}
    if len(head) != 3:
        raise ValueError('Unclosed frontmatter')
    try:
        if any(isinstance(t, yaml.tokens.AliasToken) for t in yaml.scan(head[1])):
            raise ValueError('YAML aliases not supported')
        return _mapping(yaml.safe_load(head[1]) or {})
    except yaml.YAMLError:
        raise ValueError('Invalid frontmatter') from None


def _roles(root, client, config):
    inline = _mapping(config.get('agent', {})) if client == 'opencode' else {}
    roles = {r: v for r, v in inline.items() if _ID.fullmatch(r)}
    dirs = ['agents', 'agent'] if client == 'opencode' else ['agents']
    for folder in dirs:
        directory = common.source_path(root, f'.{client}/{folder}')
        if not directory or not directory.is_dir():
            continue
        for file in sorted(directory.glob('*.md')):
            if not _ID.fullmatch(file.stem) or common.is_sensitive(file.name):
                continue
            try:
                profile = _profile(root, file)
                name = profile.get('name', file.stem)
                if not isinstance(name, str) or not _ID.fullmatch(name):
                    raise ValueError('Invalid role')
                roles[name] = {**_mapping(roles.get(name, {})), **profile}
            except (ValueError, OSError, RecursionError, ImportError):
                roles[file.stem] = None
    return roles or {'default': {}}


def _server(client, cfg, settings):
    entry = _mapping(cfg.get('mcp' if client == 'opencode' else 'mcpServers', {})).get('grafit')
    if entry is None:
        return 'missing', ''
    if entry is False or any('grafit' in item.get('disabledMcpjsonServers', []) for item in settings):
        return 'denied', ''
    server = _mapping(entry)
    if server.get('disabled') or server.get('enabled') is False:
        return 'denied', ''
    cmd = server.get('command')
    if client != 'opencode':
        cmd = [cmd, *server.get('args', [])]
    if cmd not in (['grafit', 'mcp'], ['grafit-mcp']):
        return 'unsupported', ''
    env = _mapping(server.get('environment' if client == 'opencode' else 'env', {}))
    spec = env.get('GRAFIT_TOOLS', os.getenv('GRAFIT_TOOLS', 'all'))
    if not isinstance(spec, str) or '$' in spec or '{' in spec:
        return 'unsupported', ''
    # Workspace and agent scope tool calls, not the catalogue or grafit_status.
    # Never pass their values to the probe, or accept registry/endpoint overrides.
    if env.keys() - {'GRAFIT_TOOLS', 'GRAFIT_USAGE_LOG', 'GRAFIT_MCP_REFRESH', 'GRAFIT_THREADS',
                     'GRAFIT_WORKSPACE', 'GRAFIT_AGENT_ID'} or not all(isinstance(v, str) for v in env.values()):
        return 'unsupported', ''
    return 'configured', spec


def _matches(pattern, client, name):
    if not isinstance(pattern, str):
        raise ValueError('Invalid tool rule')
    if client == 'claude' and pattern == 'mcp__grafit':
        return True
    return fnmatchcase(_PREFIX[client] + name, pattern.strip()) or (
        client == 'opencode' and fnmatchcase(name, pattern.strip()))


def _listed(value, client, name):
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        raise ValueError('Invalid tool list')
    return any(_matches(p, client, name) for p in value)


def _policy(client, name, profile, settings):
    if profile.get('disable') or profile.get('disabled'):
        return 'denied', 'role_disabled'
    if client == 'opencode':
        action = 'allow'
        for layer in (*settings, profile):
            for field in ('tools', 'permission'):
                rules = layer.get(field, {})
                if isinstance(rules, str):
                    rules = {'*': rules}
                for pattern, value in _mapping(rules).items():
                    if _matches(pattern, client, name):
                        action = 'allow' if value is True else 'deny' if value is False else value
        if action != 'allow':
            return {'deny': 'denied', 'ask': 'unverified'}.get(action, 'unsupported'), 'opencode_permission'
    elif 'tools' in profile and not _listed(profile['tools'], client, name):
        return 'denied', 'role_allowlist'
    for layer in (*settings, profile):
        permissions = _mapping(layer.get('permissions', {}))
        if (_listed(layer.get('disallowedTools', []), client, name)
                or _listed(permissions.get('deny', []), client, name)):
            return 'denied', 'explicit_deny'
    if any(_listed(_mapping(layer.get('permissions', {})).get('ask', []), client, name)
           for layer in (*settings, profile)):
        return 'unverified', 'approval_required'
    return 'allowed', 'project_policy'


def _cache(root, client, role):
    key = hashlib.sha256(f'{root}\0{client}\0{role}'.encode()).hexdigest()
    return common.HOME / 'readiness' / f'{key}.json'


def _fresh(ts):
    return type(ts) in (float, int) and 0 <= time.time() - ts <= _TTL


def record(root: Path, client: str, role: str, session: str, file: Path):
    """Accept an explicit export from the active client. Never inspect transcripts or log IDs."""
    file = file.absolute()
    if (file.suffix != '.json' or common.is_sensitive(str(file)) or file.resolve() != file
            or not file.is_file() or file.stat().st_size > 1 << 20 or file.stat().st_nlink != 1):
        raise ValueError('Нужен обычный файл JSON с инвентарём сессии (до 1 МиБ)')
    data = _mapping(_clients._json(file.read_text(encoding='utf-8'), False)[0])
    if (data.get('client') != client or data.get('role') != role or data.get('session') != session
            or data.get('root') != str(root) or not _fresh(data.get('observed_at'))):
        raise ValueError('Проверь root/client/role/session и observed_at (Unix time, не старше часа)')
    states = dict.fromkeys(TOOLS, 'missing' if data.get('complete') is True else 'unverified')
    names = {_PREFIX[client] + n: n for n in TOOLS}
    if 'tools' not in data:
        raise ValueError('Нужен список tools')
    for key, state in (('tools', 'verified'), ('missing', 'missing'),
                       ('unsupported', 'unsupported'), ('denied', 'denied')):
        entries = data.get(key, [])
        if not isinstance(entries, list):
            raise ValueError('Нужны списки имён инструментов')
        for item in entries:
            name = item.get('name') if isinstance(item, dict) else item
            if not isinstance(name, str):
                raise ValueError('Неверное имя инструмента')
            if name in states or name in names:
                states[names.get(name, name)] = state
    snapshot = dict(observed_at=data['observed_at'], session=hashlib.sha256(session.encode()).hexdigest(), tools=states)
    common.atomic_json(_cache(root, client, role), snapshot, compact=True)


def _observations(root, client, role, session):
    path = _cache(root, client, role)
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 1 << 16:
            return {}
        data = _mapping(json.loads(path.read_bytes()))
        if not _fresh(data.get('observed_at')) or (session and data.get('session') != hashlib.sha256(session.encode()).hexdigest()):
            return {}
        return {n: s for n, s in _mapping(data['tools']).items()
                if n in TOOLS and s in ('verified', 'denied', 'missing', 'unsupported')}
    except (ValueError, KeyError, OSError, RecursionError):
        return {}


def _summary(states, granted, mixed):
    if granted in states:
        return mixed if len(states) > 1 else granted
    return next(s for s in ('denied', 'unsupported', 'missing', 'unverified') if s in states)


def role_access(root: Path, client=None, role=None, session=None, *, invocations=None, available_roles=None) -> list[dict]:
    root = root.resolve()
    rows = []
    for key in ([client] if client else CLIENTS):
        cfg, settings = {}, []
        try:
            cfg = _config(root, _clients.filename(root, key))
            if key == 'claude':
                settings = [_config(root, f'.claude/{file}') for file in ('settings.json', 'settings.local.json')]
            elif key == 'opencode':
                settings = [cfg]
            status, spec = _server(key, cfg, settings)
            profiles = _roles(root, key, cfg)
        except (TypeError, ValueError, OSError, RecursionError):
            status, spec, profiles = 'unsupported', '', _roles(root, key, {})
        if key == 'claude':
            # The main chat still exists when the project also defines subagents.
            # Never replace a real (possibly restricted or invalid) default profile.
            profiles.setdefault('default', {})
        if available_roles is not None:
            available_roles[key] = sorted(profiles)
        enabled = set(TOOLS)
        if spec and spec.strip().lower() != 'all':
            try:
                from .mcp_server import tool_enabled
                enabled = {n for n in TOOLS if tool_enabled(n, spec)}
            except (ImportError, SystemExit, ValueError):
                status = 'unsupported'
        if invocations is not None and status == 'configured':
            cmd = cfg['mcp' if key == 'opencode' else 'mcpServers']['grafit']['command']
            invocations[key] = (cmd[0] if key == 'opencode' else cmd, spec)
        for name, profile in profiles.items():
            if role is not None and role != name:
                continue
            observed = _observations(root, key, name, session)
            tools = {}
            for tool in TOOLS:
                try:
                    access, why = _policy(key, tool, _mapping(profile), settings)
                    if access == 'allowed' and status != 'configured':
                        access, why = status, 'server_' + status
                    elif access == 'allowed' and tool not in enabled:
                        access, why = 'denied', 'server_profile'
                except (TypeError, ValueError):
                    access, why = 'unsupported', 'invalid_policy'
                tools[tool] = dict(access=access, reason=why, runtime=observed.get(tool, 'unverified'))
            access = _summary({v['access'] for v in tools.values()}, 'allowed', 'partial')
            runtime = _summary({v['runtime'] for v in tools.values()}, 'verified', 'verified')
            rows.append(dict(client=key, role=name, config=status, access=access, runtime=runtime,
                             available=sum(v['runtime'] == 'verified' for v in tools.values()),
                             total=len(tools), tools=tools))
    return rows


def missing_role_hints(role, available_roles):
    name = role if _ID.fullmatch(role) and role not in ('.', '..') else '<имя>'
    for client, roles in available_roles.items():
        yield f'{client}: роли проекта: {", ".join(roles)}.'
        if client == 'claude':
            yield ('CLAUDE.md задаёт инструкции, GRAFIT_TOOLS в .mcp.json — набор инструментов сервера, '
                   'а не роль Claude. Для основного чата: '
                   'grafit readiness --client claude --role default. '
                   f'Для субагента проверь .claude/agents/{name}.md и поле name в YAML.')
        elif client == 'opencode':
            yield 'Проверь agent в opencode.json(c) или профили .opencode/agents/ и .opencode/agent/.'
        else:
            yield f'Проверь .omp/agents/{name}.md и поле name в YAML.'


def role_summary(root: Path, *, access=None) -> list[dict]:
    fields = ('client', 'role', 'config', 'access', 'runtime', 'available', 'total')
    rows = role_access(root) if access is None else access
    return [{key: row[key] for key in fields} for row in rows]
