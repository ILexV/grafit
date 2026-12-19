"""Локальные, выводные связи контрактов. Область — только переданные рабочие деревья.

Не выполняем код, не обращаемся к графу и не сохраняем исходники. Совпавший
маршрут/имя — свидетельство, но не доказательство вызова конкретного сервиса.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import OrderedDict, defaultdict
from hashlib import blake2b
from pathlib import Path
import os
import re
import stat
from threading import Lock
from typing import NamedTuple

from . import common


class _Field(NamedTuple):
    name: str
    type: str
    nullable: bool
    required: bool
    values: frozenset[str] = frozenset()


class _Site(NamedTuple):
    role: str
    name: str
    line: int
    method: str = ""
    fields: tuple[_Field, ...] | None = None
    authority: tuple[bytes, int] | None = None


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
    rf"(?P<fn>(?:map|http)?(?:{_VERBS})(?:Mapping|(?:AsJson|FromJson|String|Stream|ByteArray)?Async)?|"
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


def _host(name):
    # No hostnames or URL credentials in the contract cache or reports.
    return blake2b(name.lower().encode(), digest_size=16).digest()


def _authority(raw):
    match = re.match(r'^(?:https?:)?//([\w.-]+|\[::1\]|[+*]):(\d{1,5})(?=[/?#]|$)', raw, re.I)
    if match and 0 < int(match[2]) <= 65535:
        return _host(match[1]), int(match[2])
    return None


def _calls(code, strings, line):
    bases = {m[1]: value for m in _BASE.finditer(code)
             if (value := strings[m.start(2)]).startswith(("/", "http://", "https://"))}
    for binding in re.finditer(r'\b(?:app\.Run(?:Async)?|Urls\.Add|UseUrls)\s*\(\s*(\x01)', code):
        for url in strings[binding.start(1)].split(';'):
            if authority := _authority(url.strip()):
                yield _Site("binding", "", line(binding.start()), authority=authority)
    for binding in re.finditer(r'\b(?:ListenAnyIP|ListenLocalhost|app\.listen)\s*\(\s*(\d{1,5})\s*[,)]', code):
        if 0 < int(binding[1]) <= 65535:
            host = "localhost" if binding[0].startswith("ListenLocalhost") else "*"
            yield _Site("binding", "", line(binding.start()), authority=(_host(host), int(binding[1])))
    groups = {}
    for group in _GROUP.finditer(code):
        parent = group[0].split("=", 1)[1].partition(".")[0].strip()
        groups[group[1]] = groups.get(parent, "").rstrip("/") + "/" + strings[group.start(2)].lstrip("/")
    controllers = [(m.end(), strings[m.start(1)].replace("[controller]", m[2].removesuffix("Controller")))
                   for m in _CONTROLLER.finditer(code)]
    for attr in re.finditer(rf"\[Http({_VERBS})(?:\(\s*\))?\s*\]", code, re.I):
        prefix = next((p for start, p in reversed(controllers) if start <= attr.start()), "")
        if prefix and (path := _path(prefix, bases)):
            yield _Site("route", path, line(attr.start()), attr[1].upper())
    for m in _CALL.finditer(code):
        owner, fn = m["owner"] or "", m["fn"].lower()
        raw = strings.get(m.end() - 1, "")
        pos = line(m.start())
        if fn in {"on", "once", "subscribe", "subscribemessage", "addeventlistener",
                  "publish", "emit", "sendasync"}:
            if fn in {"publish", "subscribe"} and re.search(r"kafka|consumer|producer|channel|rabbit", owner, re.I):
                continue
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
            method = re.sub(r"^(?:http|map)|(?:mapping|(?:asjson|fromjson|string|stream|bytearray)?async)$", "", fn)
        if not re.fullmatch(_VERBS, method, re.I):
            continue
        if not route and raw.startswith(("${", "{")):
            # An interpolated base URL isn't a path segment.
            base = re.match(r"^\$?\{([\w.]*?(?:baseurl|baseuri|endpoint|host))\}(?=/)", raw, re.I)
            if base and base[1] not in bases:
                raw = raw[base.end():]
        path = _path(raw, bases, prefix)
        if path:
            authority = None
            if not route:
                base = re.match(r"^\$?\{(\w+)\}(?=/)", raw)
                authority = _authority(bases.get(base[1], raw) if base else raw)
            yield _Site("route" if route else "call", path, pos, method.upper(), authority=authority)


# Только литералы в известных позициях API брокеров. Имена транспорта — часть
# ключа, даже если два разных брокера используют одну и ту же строку.
_BROKER = re.compile(
    r"\b(?:(\w+)\s*\.\s*)?(BasicPublish(?:Async)?|basic_publish|BasicConsume(?:Async)?|basic_consume|"
    r"sendToQueue|publish|consume|QueueBind(?:Async)?|queue_bind|bindQueue|Produce(?:Async)?|"
    r"send|subscribe|KafkaListener|KafkaConsumer|RabbitListener|ReceiveEndpoint|TopicEndpoint|GetSendEndpoint)"
    r"\b(?:\s*<[^;()]{1,120}>)?\s*\(\s*", re.I)
_MT = re.compile(
    r"\b(?:IConsumer\s*<\s*(?P<consumer>\w+)|(?:Publish|Send)\s*(?:<\s*(?P<generic>\w+)\s*>\s*\("
    r"|\(\s*new\s+(?P<instance>\w+)\b))")
_ARG = re.compile(r"\s*(?:\{\s*)?(?:(\w+)\s*[:=]\s*)?(?:\[\s*)?(\x01)")
_MT_URI = re.compile(r"\b(?:new\s+Uri\s*\(\s*)?(\x01)")
_DESTINATION = re.compile(r"[\w.-]{1,120}")


def _brokers(code, strings, line):
    bindings = []
    queues = defaultdict(list)
    for m in _BROKER.finditer(code):
        owner, fn = (m[1] or "").lower(), m[2].lower().removesuffix("async")
        is_kafka = fn in {"produce", "subscribe", "send", "kafkalistener", "kafkaconsumer"}
        if fn in {"subscribe", "send", "publish", "consume"} and not re.search(
                r"kafka|consumer|producer|channel|rabbit|amqp|^ch$", owner):
            continue
        if fn == "getsendendpoint":
            uri = _MT_URI.match(code, m.end())
            if uri and (value := strings[uri.start(1)]).startswith("queue:") and _DESTINATION.fullmatch(value[6:]):
                yield _Site("masstransit", value[6:], line(m.start()), "queue")
            continue
        args = {}
        for i, part in enumerate(re.finditer(r"[^,;)]+", code[m.end():m.end() + 1024])):
            if i > 6:
                break
            end = part.end()
            arg = _ARG.match(part[0])
            if arg:
                value = strings[m.end() + part.start() + arg.start(2)]
                args[(arg[1] or str(i)).lower().replace("_", "")] = value
            if code[m.end() + end:m.end() + end + 1] != ",":
                break
        first = args.get("0", "")
        if fn in {"queuebind", "queue_bind", "bindqueue"}:
            bindings.append((args.get("queue", first), args.get("exchange", args.get("1")),
                             args.get("routingkey", args.get("2"))))
            continue
        if fn in {"basicpublish", "basic_publish", "publish"}:
            exchange = args.get("exchange", first if "0" in args else None)
            key = args.get("routingkey", args.get("1"))
            if exchange is None or not key or (exchange and not _DESTINATION.fullmatch(exchange)):
                continue
            if _DESTINATION.fullmatch(key):
                yield _Site("rabbitmq", f"{exchange}:{key}" if exchange else key, line(m.start()),
                            "binding" if exchange else "queue")
            continue
        if is_kafka or fn == "topicendpoint":
            topic = args.get("topic", args.get("topics", first))
            if _DESTINATION.fullmatch(topic):
                yield _Site("listen" if fn in {"subscribe", "kafkalistener", "kafkaconsumer", "topicendpoint"} else "kafka",
                            topic, line(m.start()), "topic")
        else:
            queue = args.get("queue", args.get("queues", first))
            if _DESTINATION.fullmatch(queue):
                transport = "masstransit" if fn == "receiveendpoint" else "rabbitmq"
                queues[queue].append(line(m.start()))
                yield _Site("listen", queue, line(m.start()), transport)
    for queue, exchange, key in bindings:
        if exchange and key and _DESTINATION.fullmatch(exchange) and _DESTINATION.fullmatch(key):
            for pos in queues.get(queue, ()):
                yield _Site("listen", f"{exchange}:{key}", pos, "binding")
    for m in _MT.finditer(code):
        yield _Site("listen" if m["consumer"] else "masstransit",
                    m["consumer"] or m["generic"] or m["instance"], line(m.start()), "message")


_TS_MEMBER = re.compile(r"(?:readonly\s+)?(\w+)\s*(\?)?\s*:\s*(.+)")
_CS_MEMBER = re.compile(r"(?:(?:public|init|virtual|override)\s+)*(required\s+)?"
                        r"([\w.?\[\]<>]+)\s+(\w+)(\s*=\s*[^,;]+)?")
_TYPE_NAME = re.compile(r"[\w.]+(?:<[\w.?\[\]<>]+>)?(?:\[\])?")
_VALUE = re.compile(r"[\w.-]{1,64}")


def _field(name, raw, required, values=()):
    # Значения перечислений нужны для сравнения, в ответ не попадают.
    literals = frozenset(values)
    parts = [s.strip() for s in raw.split("|")]
    nullable = "null" in parts or "None" in parts or raw.endswith("?")
    parts = [s for s in parts if s not in {"undefined", "null", "None"}]
    if not literals and len(parts) != 1:
        return None
    kind = "enum" if literals else parts[0].removesuffix("?")
    if not _TYPE_NAME.fullmatch(kind) or len(kind) > 128 or len(name) > 128:
        return None
    return _Field(name, kind, nullable, required, literals)


def _schema(rel, m, code, strings, pairs):
    """Читаем лишь однозначные объявления. Неполный разбор ≠ пустая модель."""
    start = m.end()
    header = re.compile(r"\s*(?:=\s*)?([({])").match(code, start)
    if not header or (end := pairs.get(header.end() - 1)) is None or end - start > 32768:
        return None
    body = code[header.end():end]
    if re.match(r"enum\b", m[0]):
        values = set()
        for i, member in enumerate(re.finditer(r"[^,]+", body)):
            if not member[0].strip():
                continue
            token = re.fullmatch(r"\s*(\w+)\s*(?:=\s*(\x01|-?\d+)\s*)?", member[0])
            if not token:
                return None
            val = token[2] or str(i)
            if val == "\x01":
                val = strings[header.end() + member.start() + token.start(2)]
                if not _VALUE.fullmatch(val):
                    return None
            values.add(token[1] + "=" + val)
        return (_Field("", "enum", False, True, frozenset(values)),)
    cs = rel.endswith(".cs")
    if not cs and not rel.endswith((".ts", ".tsx", ".mts", ".cts")):
        return None
    positional = header[1] == "("
    if cs and not positional:
        body = re.sub(r"\{\s*get\s*;\s*(?:(?:set|init)\s*;\s*)?\}(?:\s*=\s*[^;]*;)?", ";", body)
    fields = []
    separator = r"[^,;]+" if cs else r"[^,;\n]+"
    for item in re.finditer(separator, body):
        raw = item[0].strip()
        if not raw:
            continue
        if cs:
            match = _CS_MEMBER.fullmatch(raw)
            if not match:
                return None
            required = bool(match[1]) or (positional and not match[4])
            field = _field(match[3], match[2], required)
        else:
            match = _TS_MEMBER.fullmatch(raw)
            if not match:
                return None
            literals = [strings[header.end() + item.start() + q.start()] for q in re.finditer("\x01", item[0])]
            if literals and (not all(_VALUE.fullmatch(v) for v in literals)
                             or not re.fullmatch(r"(?:\x01|null|undefined|[|\s])+", match[3])):
                return None
            field = _field(match[1], match[3], not match[2] and "undefined" not in match[3], literals)
        if field is None:
            return None
        fields.append(field)
    return tuple(fields) if len({f.name.casefold() for f in fields}) == len(fields) else None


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
    sites.extend(_brokers(code, strings, line))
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
    declared = set()
    pairs, stack = {}, []
    for bracket in re.finditer(r"[{}()]", code):
        if bracket[0] in "{(":
            stack.append(bracket.start())
        elif stack and code[stack[-1]] == ("{" if bracket[0] == "}" else "("):
            pairs[stack.pop()] = bracket.start()
        elif rel.endswith((".cs", ".ts", ".js", ".tsx")):
            sites.append(_Site("invalid", "", line(bracket.start())))
            break
    if stack and rel.endswith((".cs", ".ts", ".js", ".tsx")):
        sites.append(_Site("invalid", "", line(stack[0])))
    for m in _DECL.finditer(code):
        if shared or _TYPE.fullmatch(m[1]) or m[0].startswith("enum "):
            declared.add(m[1])
            role = "enum" if m[0].startswith("enum ") else "type"
            sites.append(_Site(role, m[1], line(m.start(1)), fields=_schema(rel, m, code, strings, pairs)))
    uses = {}
    for m in _IMPORT.finditer(code):
        if _SHARED.search(strings[m.start(2)]):
            for name in re.finditer(r"\b[A-Z]\w*\b", m[1]):
                uses.setdefault(name[0], m.start(1) + name.start())
    for m in _TYPE.finditer(code):
        uses.setdefault(m[0], m.start())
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


_BROKERS = {"kafka", "rabbitmq", "masstransit"}
_TS = (".ts", ".tsx", ".mts", ".cts")
_BACKEND = (".cs", ".py", ".java", ".kt", ".go")


class _Index:
    """Снимок одного проекта; не хранит исходники или результаты чужого запроса."""

    def __init__(self, project):
        self.project = project
        self.watch = {}
        self.defaults = common.default_ignore()
        self.patterns = self.defaults.copy()
        self.files = {}
        self.sources = []
        self.targets = defaultdict(list)
        self.routes = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
        self.invalid = set()
        self.partial = False

    def add(self, rel, sites):
        self.files[rel] = sites
        if any(site.role == "invalid" for site in sites):
            self.invalid.add(rel)
        for site in sites:
            address = _Location(self.project, rel, site.line)
            if site.role in {"call", "send", "use"} or site.role in _BROKERS:
                self.sources.append((site, address))
            elif site.role == "route":
                parts = site.name.split("/")
                mask = tuple(i for i, part in enumerate(parts) if not part.startswith("{"))
                key = tuple(parts[i] for i in mask)
                self.routes[site.method, len(parts)][mask][key].append((site, address))
            else:
                self.targets[site.role, site.name, site.method].append((site, address))
                if site.role == "type" and rel.endswith(_TS):
                    self.sources.append((site, address))

    def fresh(self):
        # Изменение содержимого не меняет mtime каталога. Проверяем и сами
        # исходники, но не обходим повторно игнорируемые каталоги и прочие файлы.
        return (not self.partial and self.defaults == common.default_ignore()
                and all(_signature(os.stat(path, follow_symlinks=False)) == sig
                        for path, sig in self.watch.items()))


_PROJECTS = OrderedDict()


def _eligible(rel, patterns):
    name = rel.rsplit("/", 1)[-1]
    return (not name.startswith("test_") and name.rpartition(".")[2].lower() in _EXT
            and ".min." not in name and common.kind_matches(rel, "code", "prod")
            and not common.is_ignored(rel, patterns))


def _index(project: str, root: Path) -> _Index:
    root = Path(root).absolute()
    key = project, root
    index = _Index(project)
    if root == Path(root.anchor) or not common.source_path(root, "."):
        index.partial = True
        return index
    with _LOCK:
        old = _PROJECTS.get(key)
        if old:
            _PROJECTS.move_to_end(key)
    try:
        if old and old.fresh():
            return old
    except OSError:
        pass  # путь исчез или был перемещён
    try:
        parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            index.watch[root] = _signature(os.fstat(parent))
            for name in (".graphifyignore", ".gitignore"):
                try:
                    st = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                text = _read(root, name, parent, name, st)
                if text is None:
                    index.partial = True
                    return index
                index.watch[root / name] = _signature(st)
                index.patterns.extend(p for raw in text.splitlines() if (p := common.parse_ignore_line(raw)))
                break
            _walk(root, parent, "", index)
        finally:
            os.close(parent)
    except OSError:
        index.partial = True
    with _LOCK:
        _PROJECTS[key] = index
        if len(_PROJECTS) > 16:
            _PROJECTS.popitem(last=False)
    return index


def _walk(root, parent, prefix, index, visitor=None):
    # Не разыменовываем ссылки даже для классификации каталогов. openat
    # относительно открытого каталога защищает и от подмены.
    with os.scandir(parent) as entries:
        for entry in entries:
            if len(index.watch) >= 50000 or len(index.sources) >= 100000:
                index.partial = True
                break
            name = entry.name
            rel = prefix + name
            template = (visitor and re.fullmatch(r"_?env[\w.-]*\.example", name, re.I)
                        and not _PRIVATE.search(name.lstrip("_")[3:]))
            if (name.startswith(".") or not name.isprintable() or common.is_sensitive(rel)
                    or (_PRIVATE.search(name) and not template)):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if template or name.lower() in _SKIP or common.is_sensitive(rel + "/") or prefix.count("/") > 80:
                        continue
                    if not any(p.startswith("!") for p in index.patterns) and common.is_ignored(rel + "/", index.patterns):
                        continue
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    try:
                        index.watch[root / rel] = _signature(os.fstat(child))
                        try:
                            os.stat(".git", dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError:
                            _walk(root, child, rel + "/", index, visitor)
                    finally:
                        os.close(child)
                    continue
                if visitor:
                    if entry.is_file(follow_symlinks=False) and not common.is_ignored(rel, index.patterns):
                        visitor(rel, parent, entry)
                    continue
                if not _eligible(rel, index.patterns) or not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
                sig = index.watch[root / rel] = _signature(st)
                key = root, rel, sig
                with _LOCK:
                    sites = _CACHE.get(key)
                    if sites is not None:
                        _CACHE.move_to_end(key)
                if sites is None:
                    text = _read(root, rel, parent, name, st)
                    if text is None:
                        index.invalid.add(rel)
                        continue
                    sites = _extract(rel, text)
                    with _LOCK:
                        _CACHE[key] = sites
                        if len(_CACHE) > 16384:
                            _CACHE.popitem(last=False)
                index.add(rel, sites)
            except OSError:
                index.partial = True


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


def _candidates(indexes, site):
    if site.role == "call":
        matches = [item for index in indexes for item in _routes_for(index.routes, site)]
        # Предпочтение статического пути должно действовать и между проектами.
        if len(matches) > 1:
            best = min(t.name.count("{") for t, _ in matches)
            matches = [item for item in matches if item[0].name.count("{") == best]
        return "http", matches
    if site.role in _BROKERS:
        kind = site.role if site.method == "queue" else site.method
        relation, key = site.role, ("listen", site.name, kind)
    elif site.role == "send":
        relation, key = "ws", ("receive", site.name, "")
    else:
        relation, key = "dto", ("type", site.name, "")
    return relation, [item for index in indexes for item in index.targets.get(key, ())
                      if site.role != "type" or item[1].file.endswith(_BACKEND)]


def _edges(indexes, query=""):
    needle = query.strip().casefold()
    pattern = _PARAM.sub("{}", needle) if "/" in needle else ""
    for site, source in (item for index in indexes for item in index.sources):
        relation, candidates = _candidates(indexes, site)
        for other, target in candidates:
            if relation == "http":
                contract = f"{site.method} {other.name}"
                parameter = "{" in other.name
                details = "метод и шаблон пути" if parameter else "метод и точный путь"
                score = 0.86 if parameter else 0.95
            elif relation in _BROKERS:
                contract, details, score = site.name, "публикация и обработчик: " + site.method, 0.88
            elif relation == "ws":
                contract, details, score = site.name, "публикация и подписка: имя события", 0.85
            elif site.role == "type":
                contract, details, score = site.name, "одноимённые типы TS и сервера, сверить поля", 0.5
            else:
                contract, details, score = site.name, "ссылка и объявление: имя типа", 0.7
            if needle and needle not in " ".join((relation, contract, *source[:2], *target[:2])).casefold():
                if not (relation == "http" and pattern and pattern in _PARAM.sub("{}", contract.casefold())):
                    continue
            if len(candidates) > 1 and relation in {"http", "dto"}:
                details += f", кандидатов: {len(candidates)}"
                score -= 0.15
            yield dict(relation=relation, contract=contract, details=details, confidence=round(score, 2),
                       source=source._asdict(), target=target._asdict())


def links(roots: dict[str, Path], query: str = "") -> list[dict]:
    """HTTP вызов → маршрут, WS и брокеры → подписка, использование DTO → объявление.

    roots — уже выбранные вызывающим кодом проекты реестра. Все пути в результате
    относительные, строки с единицы. Ни реестр, ни соседние проекты не сканируются.
    """
    indexes = [_index(project, root) for project, root in roots.items()]
    return sorted(_edges(indexes, query),
                  key=lambda r: (-r["confidence"], r["contract"], *r["source"].values(), *r["target"].values()))
