"""Static React route → page → named API export evidence, never a runtime verdict."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import posixpath
import re

from .review_graph import _target


_PAGE = re.compile(r'(?:^|/)(?:pages|views)/|(?:Page|View)\.[jt]sx?$')
_EXPORT = re.compile(r'\bexport\s+(?:(?:async\s+)?function\s+(\w+)\s*\(|'
                     r'const\s+(\w+)\s*=\s*(?:async\s+)?\()')
_IMPORT = re.compile(r'\bimport\s+(?:(\w+)\s*,?\s*)?(?:\{([^{}]+)\})?\s*from\s*(\x01)')
_ROUTER = re.compile(r'\b(?:create(?:Browser|Hash|Memory)Router|useRoutes)\s*(\()\s*\[|<Route\b')
_LAZY_BINDING = re.compile(r'\bconst\s+(\w+)\s*=\s*(?:React\.)?lazy\s*\(\s*\(\s*\)\s*=>\s*import\s*\(\s*(\x01)')
_MODULE = re.compile(r'(?:\.\.?|@)/[\w./-]{1,512}')
_LAZY = re.compile(r'\blazy\s*:\s*[^,;{}]{0,160}?\bimport\s*\(\s*(\x01)\s*\)')
_COMPONENT = re.compile(r'\b(?:element\s*[:=]\s*[{(]?\s*<|Component\s*[:=]\s*\{?\s*)([A-Z]\w*)')
_USAGE = re.compile(r'(?<![.\w$])(\w+)\s*(?=\(|[,}])')


def _bindings(code, strings):
    for match in _IMPORT.finditer(code):
        module = strings[match.start(3)]
        if not _MODULE.fullmatch(module):
            continue
        if match[1]:
            yield match[1], (module, 'default', match.end())
        for spec in (match[2] or '').split(','):
            if name := re.fullmatch(r'\s*(\w+)(?:\s+as\s+(\w+))?\s*', spec):
                yield name[2] or name[1], (module, name[1], match.end())


def _exports(site_type, code, pairs, line, calls):
    # Only attribute calls within the declaration, not the next top-level statement.
    for decl in _EXPORT.finditer(code):
        close = pairs.get(decl.end() - 1)
        if close is None:
            continue
        body = re.match(r'\s*(?::[^;{}=]{1,200})?\s*(=>\s*)?(\{)?', code[close + 1:close + 256])
        start = close + body.end()
        if body[2] and start in pairs:
            stop = pairs[start]
        elif decl[2] and body[1]:
            end = re.search(r'[;\n]', code[start + 1:start + 2049])
            stop = start + 1 + end.start() if end else start + 1
        else:
            continue
        for i in range(bisect_left(calls, line(start)), bisect_right(calls, line(stop))):
            yield site_type('spa_export', decl[1] or decl[2], calls[i])


def evidence(site_type, rel, code, strings, pairs, line, sites):
    """Use the contracts scanner's masked tokens; don't read or retain source a second time."""
    if 'export' in code:
        calls = sorted(s.line for s in sites if s.role in ('call', 'candidate'))
        if calls:
            yield from _exports(site_type, code, pairs, line, calls)
    router = _ROUTER.search(code)
    page = _PAGE.search(rel)
    if not router and not page:
        return
    imports = dict(_bindings(code, strings))
    if router:
        for decl in _LAZY_BINDING.finditer(code):
            module = strings[decl.start(2)]
            if _MODULE.fullmatch(module):
                imports[decl[1]] = (module, 'default', decl.end())
    while router:
        start = router.end()
        if router[1]:
            stop = pairs.get(router.start(1), start)
        else:
            # Only attributes of this Route, not arbitrary JSX elsewhere in the file.
            stop = max(start, code.find('>', start, start + 2048))
        concrete = False
        for lazy in _LAZY.finditer(code, start, stop):
            module = strings[lazy.start(1)]
            if _MODULE.fullmatch(module):
                concrete = True
                yield site_type('spa_route', module, line(lazy.start()))
        for component in _COMPONENT.finditer(code, start, stop):
            if binding := imports.get(component[1]):
                concrete = True
                yield site_type('spa_route', binding[0], line(component.start()))
            elif component[1] == 'Navigate':
                concrete = True
        if concrete:
            yield site_type('spa_router', '', line(router.start()))
        router = _ROUTER.search(code, stop)
    if page and imports:
        for use in _USAGE.finditer(code):
            binding = imports.get(use[1])
            if binding and use.start() > binding[2]:
                module, name, _ = imports.pop(use[1])
                yield site_type('spa_use', module, line(use.start()), name)


def _root(file):
    return file[:file.rfind('src/') + 4] if file.startswith('src/') or '/src/' in file else ''


class Routes:
    def __init__(self, index):
        self.pages = defaultdict(list)
        self.routers = {}
        self.routed = {}
        self.exports = defaultdict(set)
        for (role, path, name), rows in index.targets.items():
            if not role.startswith('spa_'):
                continue
            for _, loc in rows:
                if loc.file in index.invalid:
                    continue
                if role == 'spa_export':
                    self.exports[loc].add(path)
                    continue
                root = _root(loc.file)
                if role == 'spa_router':
                    self.routers[root] = min(loc, self.routers.get(root, loc))
                    continue
                module = (posixpath.relpath(root + path[2:], posixpath.dirname(loc.file))
                          if path.startswith('@/') else path)
                target = _target(loc.file, module, index.files)
                if not target or target in index.invalid:
                    continue
                if role == 'spa_use':
                    self.pages[target, name].append(loc)
                elif role == 'spa_route':
                    self.routed[target] = min(loc, self.routed.get(target, loc))

    def describe(self, loc):
        pages = ()
        if _PAGE.search(loc.file):
            pages = (loc,)
        elif len(names := self.exports.get(loc, ())) == 1:
            pages = self.pages.get((loc.file, next(iter(names))), ())
        # Prefer positive evidence if the same action is used by multiple pages.
        for page in sorted(pages, key=lambda p: (p.file not in self.routed, p)):
            router = self.routed.get(page.file) or self.routers.get(_root(page.file))
            if router:
                return {'reachability': 'routed' if page.file in self.routed else 'no_route_found',
                        'route_evidence': {'page': page._asdict(), 'router': router._asdict()}}
        return {'reachability': 'unknown'}
