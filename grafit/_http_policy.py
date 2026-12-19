"""Per-source-project policy for missing providers only. No patterns or executable config."""
from __future__ import annotations

import json
import os
from pathlib import PurePosixPath
import re

from . import contracts as c


_FRONTEND = ('.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs', '.mts', '.cts', '.vue', '.svelte')
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError('duplicate key')
    return obj


def _valid(rule):
    if not isinstance(rule, dict) or not rule.keys() & {'client', 'file', 'path'}:
        return False
    for key, value in rule.items():
        if not isinstance(value, str) or not 0 < len(value) <= 2048 or not value.isprintable():
            return False
        if key == 'client':
            if not re.fullmatch(r'[\w$][\w.$-]*', value):
                return False
        elif key == 'file':
            if value.startswith('/') or '\\' in value or set(value.split('/')) & {'', '.', '..'}:
                return False
        elif key == 'path':
            if not re.fullmatch(r'/[\w./{}%~-]*', value) or '//' in value:
                return False
        elif key != 'method' or not re.fullmatch(c._VERBS.upper(), value):
            return False
    return True


def exclusions(root, errors):
    # Pin both directories. In particular, never follow a symlink to a user's ~/.grafit.
    try:
        parent = os.open(root, _DIRECTORY)
        try:
            folder = os.open('.grafit', _DIRECTORY, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            st = os.stat('interfaces.json', dir_fd=folder, follow_symlinks=False)
            if st.st_size > 65536:
                raise ValueError('size')
            text = c._read(root, '.grafit/interfaces.json', folder, 'interfaces.json', st)
        finally:
            os.close(folder)
        data = json.loads(text or '', object_pairs_hook=_unique)
        if not isinstance(data, dict) or data.keys() != {'http_exclude'}:
            raise ValueError('keys')
        rules = data['http_exclude']
        if not isinstance(rules, list) or len(rules) > 128 or not all(map(_valid, rules)):
            raise ValueError('rules')
        return rules
    except FileNotFoundError:
        return ()
    except (OSError, ValueError, RecursionError):
        errors.add('invalid_http_exclusions')
        return ()


def excluded(rules, site, loc):
    if (site.name == '/version.json' and site.method in {'GET', 'HEAD'} and not site.absolute
            and loc.file.endswith(_FRONTEND)):
        return True
    if not rules:
        return False
    stem = PurePosixPath(loc.file).stem
    return any(('client' not in rule or rule['client'] in (site.owner, stem))
               and rule.get('path', site.name) == site.name and rule.get('file', loc.file) == loc.file
               and rule.get('method', site.method) == site.method for rule in rules)


def alternatives(indexes, index, site, loc, matches, verbs):
    """A sibling product implementing the verb cannot fix the local SPA's own API."""
    if matches:
        if (site.absolute or not loc.file.endswith(_FRONTEND)
                or any(target.project == loc.project for _, target in matches)):
            return ()
        indexes = (index,)
    result = []
    for method in verbs:
        if method != site.method:
            for route, target in c._candidates(indexes, site._replace(method=method))[1]:
                # A catch-all like /users/{id} is weaker than a matching remote /users/me.
                if matches and route.name.replace('v{version}', 'v').count('{') > site.name.count('{'):
                    continue
                result.append(dict(target._asdict(), method=method, path=route.name))
    return sorted(result, key=lambda r: (r['project'], r['file'], r['line'], r['method']))[:8]
