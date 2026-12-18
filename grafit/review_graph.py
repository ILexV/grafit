"""Локальный граф двух версий без загрузки в БД. Узлы — пути, рёбра — импорты и вызовы."""
from __future__ import annotations

import ast
from collections import defaultdict, deque
from dataclasses import dataclass, field
import hashlib
import posixpath
import re
import warnings

from . import decls


@dataclass(frozen=True)
class Definition:
    line: int
    body: bytes
    signature: bytes


@dataclass
class Module:
    definitions: dict[str, Definition] = field(default_factory=dict)
    imports: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    approximate: bool = False


def _digest(text: str) -> bytes:
    return hashlib.blake2s(text.encode(), digest_size=16).digest()


def _python(text: str, changed: bool) -> Module:
    with warnings.catch_warnings():
        # SyntaxWarning может включать исходную строку в stderr.
        warnings.simplefilter("ignore")
        tree = ast.parse(text)
    module = Module()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            module.imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            path = "." * node.level + (node.module or "")
            module.imports.add(path)
            module.imports.update(path + ("." if node.module else "") + alias.name for alias in node.names)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                module.calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                module.calls.add(node.func.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in module.definitions:
                module.approximate = True
                continue
            if not changed:
                module.definitions[node.name] = Definition(node.lineno, b"", b"")
                continue
            if isinstance(node, ast.ClassDef):
                header = ",".join(ast.dump(x) for x in node.bases + node.keywords)
                body = "\n".join(ast.dump(x) for x in node.body
                                 if not isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
            else:
                header = ast.dump(node.args) + (ast.dump(node.returns) if node.returns else "")
                body = "\n".join(ast.dump(x) for x in node.body)
            header += "".join(ast.dump(x) for x in node.decorator_list)
            module.definitions[node.name] = Definition(node.lineno, _digest(body), _digest(type(node).__name__ + header))
    return module


_JS_IMPORT = re.compile(r'''\b(?:from\s*|import\s*\(?\s*|require\s*\(\s*)$''')
_COMMENT_STRING = re.compile(r'''//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`''', re.S)
_CALL = re.compile(r"\b([\w$]+)\s*(?:<[^<>\n]*>)?\s*\(")


def _parse(sf: str, data: bytes, changed: bool = True) -> Module:
    if not data:
        return Module()
    text = data.decode("utf-8-sig", "replace")
    if sf.endswith(".py"):
        try:
            return _python(text, changed)
        except (SyntaxError, ValueError, RecursionError):
            # Незаконченная правка: оставляем хотя бы границы объявлений.
            pass
    module = Module(approximate=True)
    lines = text.splitlines()
    for name, line, end in decls.spans(decls.declarations(sf, text), lines):
        if not changed:
            module.definitions[name] = Definition(line, b"", b"")
            continue
        block = "\n".join(lines[line - 1:end])
        match = re.search(r"=>|\{", block)
        header, body = (block[:match.start()], block[match.end():]) if match else (lines[line - 1], block)
        header = re.sub(rf"(?<![\w$]){re.escape(name)}(?![\w$])", "_", header, count=1)
        module.definitions[name] = Definition(line, _digest(body.strip()), _digest(" ".join(header.split())))
    if not sf.endswith(".py"):
        # Смотрим на токены, а не на похожий на import текст внутри строк и комментариев.
        start = 0
        for token in _COMMENT_STRING.finditer(text):
            code = text[start:token.start()]
            module.calls.update(_CALL.findall(code))
            if token[0].startswith(("'.", '".')) and _JS_IMPORT.search(code):
                module.imports.add(token[0][1:-1])
            start = token.end()
        module.calls.update(_CALL.findall(text[start:]))
        module.calls.difference_update(module.definitions)
    return module


def snapshots(sources: dict) -> tuple[dict, dict]:
    before, after = {}, {}
    for sf, (old, new) in sources.items():
        before[sf] = _parse(sf, old, changed=old is not new)
        after[sf] = before[sf] if old is new else _parse(sf, new)
    return before, after


def _target(sf: str, path: str, modules: set[str]) -> str | None:
    folder = posixpath.dirname(sf)
    if sf.endswith(".py"):
        name = path.lstrip(".")
        level = len(path) - len(name)
        roots = [posixpath.join(folder, *([".."] * (level - 1)))] if level else ["", folder, "src"]
        for root in roots:
            stem = posixpath.normpath(posixpath.join(root, name.replace(".", "/")))
            for target in (stem + ".py", posixpath.join(stem, "__init__.py")):
                if target in modules:
                    return target
    else:
        stem = posixpath.normpath(posixpath.join(folder, path))
        if stem in modules:
            return stem
        stem = stem.removesuffix(".js")
        for suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"):
            for target in (stem + suffix, stem + "/index" + suffix):
                if target in modules:
                    return target
    return None


def _edges(modules: dict, present: set[str]) -> set[tuple[str, str, str]]:
    owners = defaultdict(set)
    for sf in present:
        for name in modules[sf].definitions:
            owners[name].add(sf)
    edges = set()
    for sf in present:
        module = modules[sf]
        imports = {_target(sf, path, present) for path in module.imports}
        for target in imports - {None, sf}:
            edges.add((sf, target, "imports"))
        for name in module.calls:
            candidates = owners.get(name)
            if not candidates or sf in candidates:
                continue
            # В C# нет пофайлового импорта; совпадение имени — только гипотеза.
            targets = candidates if sf.endswith(".cs") else candidates & imports
            if len(targets) == 1:
                target = next(iter(targets))
                if target.endswith(".cs") == sf.endswith(".cs"):
                    edges.add((sf, target, "calls_inferred"))
    return edges


def _cycles(old: set, new: set, page: set) -> tuple[list, bool]:
    """Кратчайший обратный путь к каждому новому ребру; старые циклы не перечисляем."""
    neighbors = defaultdict(list)
    for a, b in sorted(new):
        neighbors[a].append(b)
    cycles = {}
    budget = 100_000
    for a, b in sorted(new - old, key=lambda e: (e[0] not in page, e)):
        parents, todo = {b: None}, deque([b])
        while todo and a not in parents:
            src = todo.popleft()
            for target in neighbors[src]:
                budget -= 1
                if budget < 0:
                    return list(cycles.values()), True
                if target not in parents:
                    parents[target] = src
                    todo.append(target)
        if a in parents:
            path = [a]
            while path[-1] != b:
                path.append(parents[path[-1]])
            if not page.isdisjoint(path):
                path.reverse()
                start = path.index(min(path))
                key = tuple(path[start:] + path[:start])
                cycles[key] = [*key, key[0]]
                if len(cycles) >= 100:
                    return list(cycles.values()), True
    return list(cycles.values()), False


def dependencies(before: dict, after: dict, changes: dict, page: set) -> tuple[dict, list, bool]:
    old = _edges(before, {sf for sf in before if changes.get(sf) not in ("A", "?")})
    new = _edges(after, {sf for sf in after if changes.get(sf) != "D"})
    cycles, partial = _cycles({(a, b) for a, b, _ in old}, {(a, b) for a, b, _ in new}, page)
    report = {}
    for key, edges in (("before", old), ("after", new), ("added", new - old), ("removed", old - new)):
        local = sorted((a, b, rel) for a, b, rel in edges if a in page or b in page)
        partial |= len(local) > 500
        report[key] = [{"from": a, "to": b, "relation": rel} for a, b, rel in local[:500]]
    report["scope"] = ("Статический граф файлов вокруг страницы: Python AST, JS/TS и C# эвристически; "
                       "calls_inferred — совпадение имени, не доказательство вызова. Не граф БД.")
    report["files_scanned"] = len(before)
    return report, cycles, partial


def renames(before: dict, after: dict, page: set) -> tuple[list, bool]:
    """Только однозначные пары удаление → добавление с теми же телом и сигнатурой."""
    removed, added = defaultdict(list), defaultdict(list)
    for sf, module in before.items():
        if module is after[sf]:
            continue
        for old, new, pairs in ((module, after[sf], removed), (after[sf], module, added)):
            for name in old.definitions.keys() - new.definitions.keys():
                d = old.definitions[name]
                if d.body != _digest(""):
                    pairs[d.body, d.signature].append({"sf": sf, "label": name, "line": d.line})
    result = []
    for key, left in removed.items():
        right = added.get(key, ())
        if len(left) != 1 or len(right) != 1:
            continue
        a, b = left[0], right[0]
        if a["sf"] in page or b["sf"] in page:
            kind = "renamed" if a["sf"] == b["sf"] else "moved" if a["label"] == b["label"] else "moved_renamed"
            result.append({"from": a, "to": b, "kind": kind, "confidence": "inferred"})
    result.sort(key=lambda row: (row["from"]["sf"], row["from"]["line"]))
    return result[:500], len(result) > 500
