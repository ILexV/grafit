"""Локальные, выводные связи контрактов. Область — только переданные рабочие деревья.

Не выполняем код, не обращаемся к графу и не сохраняем исходники. Совпавший
маршрут/имя — свидетельство, но не доказательство вызова конкретного сервиса.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import OrderedDict, defaultdict
from pathlib import Path
import os
import re
import stat
from threading import Lock
from typing import NamedTuple

from . import common


class _Site(NamedTuple):
    role: str
    name: str
    line: int
    method: str = ""


class _Location(NamedTuple):
    project: str
    file: str
    line: int


# Убираем строки и комментарии до поиска вызовов (включая закомментированные
# примеры). Маркер сохраняет позицию литерала, нужного именно как аргумент.
_QUOTED = r'''(?P<string>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)'''
_JS = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|" + _QUOTED)
_PY = re.compile(r'''\#[^\n]*|"""[\s\S]*?"""|''' + r"'''[\s\S]*?'''|" + _QUOTED)
_VERBS = "get|post|put|delete|patch|head|options"
_CALL = re.compile(
    rf"(?P<decorator>[@\[])?\b(?:(?P<owner>\w+)\s*\.\s*)?"
    rf"(?P<fn>(?:map|http)?(?:{_VERBS})(?:Mapping|(?:AsJson|FromJson)?Async)?|"
    r"route|axios|request|\w*fetch|api|authSnapshotRead|emit|publish|subscribe|on|once|"
    r"SendAsync|SubscribeMessage|addEventListener)\b(?:\s*<[^;()]{1,200}>)?\s*\(\s*"
    r"(?P<arg>[$@f]?\x01|\{)", re.I)
_OPTION = re.compile(r"\b(method|url)\s*:\s*(\x01)", re.I)
_CONCAT = re.compile(r"\s*\+\s*(\x01|encodeURIComponent\([^()]{1,120}\)|\w+(?:\.\w+)*)")
_BASE = re.compile(r"\b(?:const|let|var|string)\s+(\w+)\s*=\s*(\x01)")
_GROUP = re.compile(r"\b(\w+)\s*=\s*(?:\w+\.MapGroup\(|APIRouter\(\s*prefix\s*=)\s*(\x01)")
_CONTROLLER = re.compile(r"(?:\[Route|@Controller|@RequestMapping)\(\s*(\x01)\s*\)"
                         r"[^;{}]{0,400}?\bclass\s+(\w+)")
_PARAM = re.compile(r"(?:\$?\{[^{}]+\}|:[\w]+(?:\([^)]*\))?|<(?:\w+:)?\w+>)")
_EVENT = re.compile(r"[\w.:/-]{1,120}")
_ENVELOPE = re.compile(
    r"\b(?:send|send_json|broadcast\w*|publish\w*|send\w*Event)\(\s*"
    r"(?:JSON\.stringify\(\s*)?(?:\w+\s*,\s*)?\{\s*(?:type|event|topic)\s*:\s*(\x01)")
_DISCRIMINANT = r"\b(?:msg|message|data|payload|event|packet)\??\.(?:type|event|topic)"
_RECEIVE = re.compile(_DISCRIMINANT + r"\s*={2,3}\s*(\x01)")
_SWITCH = re.compile(r"\bswitch\s*\(\s*" + _DISCRIMINANT + r"\s*\)\s*\{")
_CASE = re.compile(r"[{}]|\bcase\s+(\x01)\s*:")
_DECL = re.compile(r"\b(?:class|interface|record(?:\s+struct)?|enum|struct|type(?=\s+\w+\s*(?:<|=|struct)))"
                   r"\s+([A-Z]\w*)")
_TYPE = re.compile(r"\b[A-Z]\w*(?:Dto|DTO|Request|Response|Payload|Event|Message|Input|Output|Result|Schema)\b"
                   r"|\b(?:Api|API)[A-Z]\w*\b")
_SHARED = re.compile(r"(?:^|[./_-])(?:shared|contracts?|types|dtos?|schemas?|api)(?:$|[./_-])", re.I)
_IMPORT = re.compile(r"\bimport\s+(?:type\s+)?\{([^{}]+)\}\s*from\s*(\x01)")


def _path(raw: str, bases: dict[str, str], prefix: str = "") -> str:
    # Не сохранять host/userinfo, query или fragment (могут содержать токены).
    if len(raw) > 2048:
        return ""
    raw = re.sub(r"^\$?\{(\w+)\}(?=/)", lambda m: bases.get(m[1], m[0]), raw)
    raw = re.sub(r"^(?:https?:)?//[^/?#]+", "", raw, flags=re.I)
    raw = re.split(r"[?#]", raw, 1)[0]
    if not raw and not prefix:
        return ""
    if raw.startswith("~/"):
        prefix, raw = "", raw[1:]
    parts = []
    for part in (prefix + "/" + raw).split("/"):
        if not part:
            continue
        if _PARAM.fullmatch(part):
            # Не выдаём произвольное выражение ${...}; сохраняем имя параметра маршрута.
            name = part.strip("{}:<>").split(":")[-1 if part.startswith("<") else 0]
            part = "{" + (name if name.isidentifier() else "param") + "}"
        if not re.fullmatch(r"[\w.{}%~-]{1,128}", part):
            return ""
        parts.append(part)
    return "/" + "/".join(parts)


def _options(code, strings, start):
    """Только верхний уровень объекта: не принять method из body или соседнего вызова."""
    result = {}
    depth = 0
    for token in re.finditer(r"[{}]|\b(?:method|url)\b", code[start:start + 4096], re.I):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
            if not depth:
                break
        elif depth == 1:
            option = _OPTION.match(code, start + token.start())
            result[token[0].lower()] = strings[option.start(2)] if option else ""
    return result


def _calls(code, strings, line):
    bases = {m[1]: value for m in _BASE.finditer(code)
             if (value := strings[m.start(2)]).startswith(("/", "http://", "https://"))}
    groups = {m[1]: strings[m.start(2)] for m in _GROUP.finditer(code)}
    controllers = [(m.end(), strings[m.start(1)].replace("[controller]", m[2].removesuffix("Controller")))
                   for m in _CONTROLLER.finditer(code)]
    for m in _CALL.finditer(code):
        owner, fn = m["owner"] or "", m["fn"].lower()
        raw = strings.get(m.end() - 1, "")
        pos = line(m.start())
        if fn in {"on", "once", "subscribe", "subscribemessage", "addeventlistener",
                  "publish", "emit", "sendasync"}:
            if fn == "addeventlistener" and not re.search(r"socket|ws", owner, re.I):
                continue
            if _EVENT.fullmatch(raw):
                role = "send" if fn in {"publish", "emit", "sendasync"} else "receive"
                yield _Site(role, raw, pos)
            continue

        if m["decorator"] == "[" and fn == "route":
            continue  # [Route(...)] задаёт префикс контроллера, не отдельный GET
        route = (m["decorator"] == "@" or fn.startswith(("map", "http")) or fn == "route"
                 or owner in groups or owner.lower() in {"app", "server", "fastify", "routes", "endpoints"}
                 or owner.lower().endswith("router"))
        prefix = groups.get(owner, "")
        if m["decorator"] and not owner:
            prefix = next((p for start, p in reversed(controllers) if start <= m.start()), "")
        end = m.end()
        while not route and (addition := _CONCAT.match(code, end)):
            raw += strings.get(addition.start(1), "{param}")
            end = addition.end()
        if m["arg"] == "{":
            if fn not in {"axios", "request", "route"}:
                continue
            options = _options(code, strings, m.end() - 1)
            raw, method = options.get("url", ""), options.get("method", "GET")
        elif fn == "route":
            methods = re.match(r"\s*,\s*methods\s*=\s*\[\s*(\x01)", code[m.end():m.end() + 512])
            method = strings[m.end() + methods.start(1)] if methods else "GET"
        elif fn.endswith("fetch") or fn in {"axios", "request", "api", "authsnapshotread"}:
            opts = re.match(r"\s*,\s*(\{|\x01)", code[end:end + 512])
            method = "GET"
            if opts and opts[1] == "{":
                method = _options(code, strings, end + opts.start(1)).get("method", "GET")
            elif opts and re.fullmatch(_VERBS, raw, re.I):
                method, raw = raw, strings[end + opts.start(1)]
        else:
            if not route and not re.search(r"axios|http|client|api|request|session|fetch", owner, re.I):
                continue  # Map.get, кэш, словарь и т.п.
            method = re.sub(r"^(?:http|map)|(?:mapping|(?:asjson|fromjson)?async)$", "", fn)
        if not re.fullmatch(_VERBS, method, re.I):
            continue
        path = _path(raw, bases, prefix)
        if path:
            yield _Site("route" if route else "call", path, pos, method.upper())


def _extract(rel: str, text: str) -> tuple[_Site, ...]:
    strings = {}

    def mask(m):
        if m.lastgroup:
            strings[m.start()] = m[0][1:-1]
            return "\x01" + " " * (len(m[0]) - 1)
        return " " * len(m[0])

    code = (_PY if rel.endswith(".py") else _JS).sub(mask, text.replace("\x01", " "))
    breaks = [m.start() for m in re.finditer("\n", text)]

    def line(pos):
        return bisect_right(breaks, pos) + 1

    sites = list(_calls(code, strings, line))
    for role, pattern in (("send", _ENVELOPE), ("receive", _RECEIVE)):
        for m in pattern.finditer(code):
            event = strings[m.start(1)]
            if _EVENT.fullmatch(event):
                sites.append(_Site(role, event, line(m.start())))

    for switch in _SWITCH.finditer(code):
        depth = 1
        for m in _CASE.finditer(code, switch.end()):
            if m[0] == "{":
                depth += 1
            elif m[0] == "}":
                depth -= 1
                if not depth:
                    break
            elif depth == 1 and _EVENT.fullmatch(event := strings[m.start(1)]):
                sites.append(_Site("receive", event, line(m.start())))

    # Один потребитель на файл и тип. Для shared/API-модулей допускаем и
    # имена без суффикса (например, import type { AgentActivity } from '@org/shared').
    shared = _SHARED.search(rel)
    declared = {m[1]: m.start(1) for m in _DECL.finditer(code) if shared or _TYPE.fullmatch(m[1])}
    uses = {}
    for m in _IMPORT.finditer(code):
        if _SHARED.search(strings[m.start(2)]):
            for name in re.finditer(r"\b[A-Z]\w*\b", m[1]):
                uses.setdefault(name[0], m.start(1) + name.start())
    for m in _TYPE.finditer(code):
        uses.setdefault(m[0], m.start())
    sites.extend(_Site("type", name, line(pos)) for name, pos in declared.items())
    sites.extend(_Site("use", name, line(pos)) for name, pos in uses.items() if name not in declared)
    return tuple(sites)


# Инвалидируем даже замену файла с сохранёнными размером и mtime. Ключ не
# зависит от имени проекта: одно дерево может передаваться под разными именами.
_CACHE: OrderedDict[tuple, tuple[_Site, ...]] = OrderedDict()
_LOCK = Lock()
_MAX_BYTES = 2 * 1024 * 1024
_EXT = {"ts", "tsx", "mts", "cts", "js", "jsx", "cjs", "mjs", "vue", "svelte", "py", "cs",
        "java", "kt", "go"}
_SKIP = {"node_modules", "dist", "build", "bin", "obj", "target", "coverage", "vendor", "venv",
         "__pycache__", "__generated__", "graphify-out", "migrations"}
_PRIVATE = re.compile(r"(?:^|[._-])(?:secrets?|credentials?|passwords?|private[-_]?key|env)(?:[._-]|$)", re.I)


def _signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read(root, rel, parent, name, st):
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > _MAX_BYTES or not common.source_path(root, rel):
        return None
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as f:
        if _signature(os.fstat(fd)) != _signature(st):
            return None
        data = f.read(_MAX_BYTES + 1)
        if b"\0" in data or len(data) != st.st_size or _signature(os.fstat(fd)) != _signature(st):
            return None
        return data.decode("utf-8", errors="replace")


def _files(root: Path):
    if root == Path(root.anchor) or root.is_symlink() or not common.source_path(root, "."):
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, flags)
    try:
        patterns = common.default_ignore()
        for name in (".graphifyignore", ".gitignore"):
            try:
                st = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            text = _read(root, name, parent, name, st)
            if text is None:
                return  # не удалось безопасно прочитать исключения
            patterns.extend(p for raw in text.splitlines() if (p := common.parse_ignore_line(raw)))
            break
        yield from _walk(root, parent, "", patterns)
    finally:
        os.close(parent)


def _walk(root, parent, prefix, patterns):
    # В отличие от os.walk, не разыменовываем ссылки даже для классификации
    # каталогов. openat относительно открытого каталога защищает и от подмены.
    with os.scandir(parent) as entries:
        for entry in entries:
            name = entry.name
            rel = prefix + name
            if name.startswith(".") or _PRIVATE.search(name) or common.is_sensitive(rel):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if name.lower() in _SKIP or common.is_sensitive(rel + "/"):
                        continue
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    try:
                        try:
                            os.stat(".git", dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError:  # не вложенный репозиторий
                            yield from _walk(root, child, rel + "/", patterns)
                    finally:
                        os.close(child)
                    continue
                if (name.startswith("test_") or name.rpartition(".")[2].lower() not in _EXT
                        or ".min." in name or not common.kind_matches(rel, "code", "prod")
                        or common.is_ignored(rel, patterns) or not entry.is_file(follow_symlinks=False)):
                    continue
                st = entry.stat(follow_symlinks=False)
                key = (root, rel, _signature(st))
                with _LOCK:
                    sites = _CACHE.get(key)
                    if sites is not None:
                        _CACHE.move_to_end(key)
                if sites is None:
                    text = _read(root, rel, parent, name, st)
                    if text is None:
                        continue
                    sites = _extract(rel, text)
                    with _LOCK:
                        _CACHE[key] = sites
                        if len(_CACHE) > 16384:
                            _CACHE.popitem(last=False)
                if sites:
                    yield rel, sites
            except OSError:
                continue  # файл удалён/перемещён во время обхода


def _routes_for(index, site):
    # У всех /api/users/:id и /api/orders/:id одна маска. Смотрим по ключу
    # статических сегментов, а не сравниваем каждый вызов с каждым маршрутом.
    parts = site.name.split("/")
    matches = []
    best = -1
    for mask, by_path in index.get((site.method, len(parts)), {}).items():
        if len(mask) < best:
            continue
        found = by_path.get(tuple(parts[i] for i in mask))
        if found:
            if len(mask) > best:  # /users/me предпочтительнее /users/:id
                best = len(mask)
                matches.clear()
            matches.extend(found)
    return matches


def links(roots: dict[str, Path], query: str = "") -> list[dict]:
    """HTTP вызов → маршрут, WS публикация → подписка, использование DTO → объявление.

    roots — уже выбранные вызывающим кодом проекты реестра. Все пути в результате
    относительные, строки с единицы. Ни реестр, ни соседние проекты не сканируются.
    """
    targets = defaultdict(list)
    routes = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    sources = []
    for project, root in roots.items():
        try:
            for rel, sites in _files(Path(root).absolute()):
                for site in sites:
                    address = _Location(project, rel, site.line)
                    if site.role in {"call", "send", "use"}:
                        sources.append((site, address))
                    elif site.role == "route":
                        parts = site.name.split("/")
                        mask = tuple(i for i, part in enumerate(parts) if not part.startswith("{"))
                        key = tuple(parts[i] for i in mask)
                        routes[site.method, len(parts)][mask][key].append((site, address))
                    else:
                        targets[site.role, site.name].append((site, address))
                        if site.role == "type" and rel.endswith((".ts", ".tsx", ".mts", ".cts")):
                            sources.append((site, address))
        except OSError:
            continue  # рабочее дерево недоступно

    needle = query.strip().casefold()
    pattern = _PARAM.sub("{}", needle) if "/" in needle else ""
    result = []
    for site, source in sources:
        if site.role == "call":
            relation = "http"
            candidates = _routes_for(routes, site)
        elif site.role == "send":
            relation = "ws"
            candidates = targets.get(("receive", site.name), ())
        else:
            relation = "dto"
            candidates = targets.get(("type", site.name), ())
            if site.role == "type":
                candidates = [(t, loc) for t, loc in candidates
                              if loc.file.endswith((".cs", ".py", ".java", ".kt", ".go"))]
        for other, target in candidates:
            if relation == "http":
                contract = f"{site.method} {other.name}"
                parameter = "{" in other.name
                details = "метод и шаблон пути" if parameter else "метод и точный путь"
                score = 0.86 if parameter else 0.95
            elif relation == "ws":
                contract, details, score = site.name, "публикация и подписка: имя события", 0.85
            elif site.role == "type":
                contract, details, score = site.name, "одноимённые типы TS и сервера, сверить поля", 0.5
            else:
                contract, details, score = site.name, "ссылка и объявление: имя типа", 0.7
            if needle and needle not in " ".join((relation, contract, *source[:2], *target[:2])).casefold():
                if not (relation == "http" and pattern and pattern in _PARAM.sub("{}", contract.casefold())):
                    continue
            if len(candidates) > 1 and relation != "ws":
                details += f", кандидатов: {len(candidates)}"
                score -= 0.15
            result.append(dict(relation=relation, contract=contract, details=details, confidence=round(score, 2),
                               source=source._asdict(), target=target._asdict()))
    return sorted(result, key=lambda r: (-r["confidence"], r["contract"], *r["source"].values(), *r["target"].values()))
