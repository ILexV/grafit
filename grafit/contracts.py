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
import posixpath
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
    authority: tuple[bytes, int | None] | None = None
    client: tuple[str, str] | None = None
    # None для регистрозависимых путей, () для ASP.NET без ограничения версии.
    api_versions: tuple[str, ...] | None = None
    absolute: bool = False
    owner: str = ""
    path_expression: str = ""


class _Location(NamedTuple):
    project: str
    file: str
    line: int


# Убираем строки и комментарии до поиска вызовов (включая закомментированные
# примеры). Маркер сохраняет позицию литерала, нужного именно как аргумент.
_QUOTED = r'''(?P<string>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)'''
_JS = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|" + _QUOTED)
_SCRIPT = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_SCRIPT_TOKEN = re.compile(_JS.pattern + r"|(?P<slash>/)")
# Только в начале выражения: не съесть деление, закрывающий тег JSX или вызов между ними.
_REGEX_PREFIX = re.compile(r"(?:[=({\[,:;!?~&|^%*]|=>|(?<!\+)\+|(?<!-)-|"
                           r"(?<![\w$.])(?:return|throw|yield|await|case|typeof|void|delete|in|of|else))\Z")
_REGEX = re.compile(r"/(?:\\[^\r\n]|\[(?:\\[^\r\n]|[^\]\\\r\n])*\]|[^/\\[\r\n])+/[dgimsuvy]*")
_CS_TOKEN = re.compile(r'(?<!\$)\$*(?P<raw>"{3,})|(?P<interp>\$@"|@\$"|\$")|'
                       r'(?P<verbatim>@"(?:[^"]|"")*")|' + _JS.pattern)
_CS_EXPRESSION = re.compile(_CS_TOKEN.pattern + r"|[{}]")
_CS_TEXT = re.compile(r'\\.|{{|["{\r\n]')
_CS_VERBATIM = re.compile(r'""|{{|["{]')
_PY = re.compile(r'''\#[^\n]*|"""[\s\S]*?"""|''' + r"'''[\s\S]*?'''|" + _QUOTED)
_VERBS = "get|post|put|delete|patch|head|options"
_CALL = re.compile(
    rf"(?P<decorator>[@\[])?\b(?:(?P<owner>\w+)\s*\.\s*)?"
    rf"(?P<fn>(?:map|http)?(?:{_VERBS})(?:Mapping|(?:AsJson|FromJson|Json|String|Stream|ByteArray)?Async)?|"
    r"route|axios|request|\w*fetch|api|authSnapshotRead|emit|publish|subscribe|on|once|"
    r"SendAsync|SubscribeMessage|addEventListener|HttpRequestMessage|MapHealthChecks)\b"
    r"(?:\s*<[^;()]{1,200}>)?\s*\(\s*"
    rf"(?:HttpMethod\.(?P<verb>{_VERBS})\s*,\s*)?"
    r"(?:string\.Create\(\s*CultureInfo\.InvariantCulture\s*,\s*)?(?P<arg>[$@f]?\x01|\{|\w+\b)", re.I)
_OPTION = re.compile(r"\b(method|url|baseURL)\s*:\s*(\x01|\w+)", re.I)
_ARGUMENT = re.compile(r"[][(){},]")
_CONFIG = re.compile(r"\s*(\{)")
_CONCAT = re.compile(r"\s*\+\s*(\x01|encodeURIComponent\([^()]{1,120}\)|\w+(?:\.\w+)*)")
_BASE = re.compile(r"\b(?:const|let|var|string)\s+(\w+)\s*=\s*([$@]?\x01|\w+\b)")
_END_VALUE = re.compile(r"[ \t]*(?:;|[\r\n]|$)")
_GROUP = re.compile(r"\b(\w+)\s*=\s*(?:\w+\.MapGroup\(|APIRouter\(\s*prefix\s*=)\s*(\x01|\w+)")
_CONTROLLER = re.compile(r"(?:\[Route|@Controller|@RequestMapping)\(\s*(\x01|\w+)\s*\)"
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
_CLIENT = re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*axios\.create\(\s*(\{)")
_CLIENT_IMPORT = re.compile(r"\bimport\s+(?:\{([^{}]+)\}|(\w+))\s*from\s*(\x01)")
_HTTP_OWNER = re.compile(r"axios|http|client|api|request|session|fetch", re.I)
_API_VERSION = re.compile(r"\[ApiVersion\(\s*(\x01)\s*\)\]")
_VERSION_PART = re.compile(r"v\{\w+:apiVersion\}", re.I)
_VERSION = re.compile(r"v(\d+(?:\.\d+)?)", re.I)
_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _cs_interpolated_end(text, opening):
    """Внутри {выражения} кавычки принадлежат вложенным строкам, а не внешней."""
    stack = [_CS_VERBATIM if "@" in opening[0] else _CS_TEXT]
    pos = opening.end()
    while token := stack[-1].search(text, pos):
        pos = token.end()
        if token.lastgroup == "interp":
            stack.append(_CS_VERBATIM if "@" in token[0] else _CS_TEXT)
        elif token.lastgroup == "raw":
            close = text.find(token["raw"], pos)
            if close < 0:
                break
            pos = close + len(token["raw"])
        elif token[0] == "{":
            stack.append(_CS_EXPRESSION)
        elif token[0] in ('"', "}"):
            stack.pop()
            if not stack:
                return pos
        elif token[0] in ("\r", "\n"):
            break
    return None


def _mask(rel, text, strings):
    tokens = _JS
    if rel.endswith(_SCRIPT):
        tokens = _SCRIPT_TOKEN
    elif rel.endswith(".cs"):
        tokens = _CS_TOKEN
    elif rel.endswith(".py"):
        tokens = _PY
    parts = []
    pos = copied = 0
    regex_allowed = True
    while token := tokens.search(text, pos):
        start, end = token.span()
        kind = token.lastgroup
        if tokens is _SCRIPT_TOKEN and kind != "string":
            # Комментарий не меняет контекст предыдущего значимого токена.
            prev = start
            while prev > pos and text[prev - 1].isspace():
                prev -= 1
            if prev > pos:
                regex_allowed = _REGEX_PREFIX.search(text, max(pos, prev - 12), prev) is not None
            if kind == "slash":
                regex = _REGEX.match(text, start) if regex_allowed else None
                if not regex:
                    pos = end
                    regex_allowed = True
                    continue
                end = regex.end()
                regex_allowed = False
        if kind == "raw":
            close = text.find(token["raw"], end)
            if close < 0:
                pos = end
                continue
            strings[start] = text[end:close]
            end = close + len(token["raw"])
        elif kind == "interp":
            close = _cs_interpolated_end(text, token)
            if close is None:
                pos = end
                continue
            strings[start] = text[end:close - 1]
            end = close
        elif kind == "verbatim":
            strings[start] = text[start + 2:end - 1].replace('""', '"')
        elif kind == "string":
            strings[start] = text[start + 1:end - 1]
            regex_allowed = False
        parts.append(text[copied:start])
        if start in strings:
            parts.append("\x01")
            start += 1
        parts.append(" " * (end - start))
        pos = copied = end
    parts.append(text[copied:])
    return "".join(parts)


def _http_url(raw, bases):
    # Не сохранять значение хоста. Учитывать и известную относительную константу baseURL.
    base = re.match(r"^\$?\{([\w.]+)\}(?=/|$)", raw)
    if base:
        if base[1] in bases:
            raw = bases[base[1]].rstrip("/") + raw[base.end():]
        elif re.search(r"(?:base_?url|base_?uri|endpoint|host|origin)$", base[1], re.I):
            return raw[base.end():], True
    return raw, bool(re.match(r"^(?:https?:)?//", raw, re.I))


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
        if _VERSION_PART.fullmatch(part):
            part = "v{version}"
        elif _PARAM.fullmatch(part):
            # Не выдаём произвольное выражение ${...}; сохраняем имя параметра маршрута.
            name = part.strip("{}:<>").split(":")[-1 if part.startswith("<") else 0]
            part = "{" + (name if name.isidentifier() else "param") + "}"
        if not re.fullmatch(r"[\w.{}%~-]{1,128}", part):
            return ""
        parts.append(part)
    return "/" + "/".join(parts)


def _options(code, strings, start, bases):
    """Только верхний уровень объекта: не принять method из body или соседнего вызова."""
    result = {}
    depth = 0
    for token in re.finditer(r"[{}]|\b(?:method|url|baseURL)\b", code[start:start + 4096], re.I):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
            if not depth:
                break
        elif depth == 1:
            option = _OPTION.match(code, start + token.start())
            result[token[0].lower()] = strings.get(option.start(2), bases.get(option[2], "")) if option else ""
    return result


def _axios_config(code, end, method):
    # После URL идёт config, а у post/put/patch сначала тело. Не принять его baseURL за настройку.
    commas = 2 if method in {"post", "put", "patch"} else 1
    depth = 0
    for delim in _ARGUMENT.finditer(code, end, end + 4096):
        if delim[0] in "[({":
            depth += 1
        elif delim[0] in "])}":
            if not depth:
                break
            depth -= 1
        elif not depth:
            commas -= 1
            if not commas:
                config = _CONFIG.match(code, delim.end())
                return config.start(1) if config else None
    return None


def _host(name):
    # No hostnames or URL credentials in the contract cache or reports.
    return blake2b(name.lower().encode(), digest_size=16).digest()


def _authority(raw):
    match = re.match(r'^(?:https?:)?//([\w.-]+|\[::1\]|[+*])(?::(\d{1,5}))?(?=[/?#]|$)', raw, re.I)
    if match and (match[2] is None or 0 < int(match[2]) <= 65535):
        return _host(match[1]), int(match[2]) if match[2] else None
    return None


def _constants(code, strings):
    # Только статические выражения: не превращать начало динамической строки в маршрут.
    bases = {}
    for m in _BASE.finditer(code):
        value = strings.get(m.end(2) - 1, bases.get(m[2]))
        if value is None or "/" not in value or len(value) > 2048:
            continue
        end = m.end()
        while addition := _CONCAT.match(code, end):
            suffix = strings.get(addition.start(1), bases.get(addition[1]))
            if suffix is None or len(value) + len(suffix) > 2048:
                break
            value += suffix
            end = addition.end()
        else:
            if _END_VALUE.match(code, end):
                bases[m[1]] = re.sub(r"^\$?\{(\w+)\}(?=/)", lambda p: bases.get(p[1], p[0]), value)
    return bases


def _imports(rel, code, strings):
    imports = {}
    for m in _CLIENT_IMPORT.finditer(code):
        path = strings[m.start(3)]
        if not re.fullmatch(r"\.\.?/[\w./-]+", path):
            continue
        module = posixpath.normpath(posixpath.join(posixpath.dirname(rel), path))
        module = re.sub(r"\.[cm]?[jt]sx?$", "", module)
        if m[2]:
            imports[m[2]] = (module, "default")
        else:
            for spec in m[1].split(","):
                if name := re.fullmatch(r"\s*(\w+)(?:\s+as\s+(\w+))?\s*", spec):
                    imports[name[2] or name[1]] = (module, name[1])
    return imports


def _dispatch(code, strings, pairs, bases, line):
    """Ручная маршрутизация C#: локальные проверки метода и пути внутри одного обработчика."""
    for body in re.finditer(r"\(\s*string\s+method\s*,\s*string\s+path\s*\)\s*\{", code):
        start = body.end()
        stop = pairs.get(start - 1, start)
        aliases = {}
        required = ""
        for check in re.finditer(r"\b(?:(?:var|bool)\s+(\w+)\s*=|if\s*\()", code[start:stop]):
            pos = start + check.end()
            end = code.find(";", pos, stop) if check[1] else pairs.get(pos - 1, -1)
            if end < pos or end - pos > 1024:
                continue
            condition = code[pos:end].strip()
            verb = re.search(rf"(?:string\.Equals\(\s*method\s*,|method\s*==)\s*HttpMethods\.({_VERBS})\b",
                             condition, re.I)
            if not verb:
                verb = re.search(rf"\bHttpMethods\.Is({_VERBS})\(\s*method\s*\)", condition, re.I)
            method = verb[1].upper() if verb else ""
            if check[1]:
                if method:
                    aliases[check[1]] = method
                continue
            if condition.startswith("!") or "||" in condition:
                if method and condition.startswith("!") and "&&" not in condition and "||" not in condition:
                    if re.match(r"\s*\{?\s*return\s+null\s*;", code[end + 1:end + 128]):
                        required = method
                continue
            method = method or aliases.get(condition.partition("&&")[0].strip(), required)
            if not method:
                continue
            path = re.search(r"(?:string\.Equals\(\s*path\s*,|path\s*==)\s*(\w+)\b", condition)
            if path and path[1] in bases:
                route = _path(bases[path[1]], bases)
            else:
                # StartsWith сам по себе не задаёт число сегментов: нужен разбор Guid-хвоста.
                tail = re.compile(r"path\.StartsWith\(\s*(\w+)\s*\+\s*(\x01)").search(code, pos, end)
                if (not tail or tail[1] not in bases or strings[tail.start(2)] != "/"
                        or not re.search(r"\w*Guid\(\s*path\.AsSpan\(", condition)):
                    continue
                route = _path(bases[tail[1]], bases)
                if route:
                    route += "/{id:guid}"
            if route:
                yield _Site("route", route, line(start + check.start()), method)


_LOCK_ALIAS = re.compile(r"\b(?:const|let|var)\s+(\w+)(?:\s*:[^=;]{1,120})?\s*=\s*navigator\s*\.\s*(?:wakeLock|locks)\b")
_LITERAL_TYPE = re.compile(r"\btype\s+(\w+)\s*=\s*\|?\s*\x01\s*\|\s*\x01|\benum\s+(\w+)\s*\{")
_TYPED_ARG = re.compile(r"\b(\w+)\s*\??\s*:\s*(\w+|\x01\s*\|\s*\x01)")
_TEMPLATE_EXPR = re.compile(r"\$\{([^{}]+)\}")


def _dynamic_path(raw, choices):
    # A helper can expand to multiple segments. An enum still matches a
    # parameterized route, but cannot be compared with literal actions.
    for match in _TEMPLATE_EXPR.finditer(raw):
        expr = match[1].strip()
        if match.start() == 0 and not expr.startswith("encodeURIComponent("):
            return "prefix"
        if expr in choices:
            return "choice"
    return ""


def _calls(rel, code, strings, pairs, line):
    bases = _constants(code, strings)
    if rel.endswith(".cs") and "HttpMethods." in code:
        yield from _dispatch(code, strings, pairs, bases, line)
    imports = _imports(rel, code, strings) if "import" in code else {}
    locks = choices = ()
    if rel.endswith(_SCRIPT):
        if "request" in code:
            locks = {"locks", "wakeLock", *(m[1] for m in _LOCK_ALIAS.finditer(code))}
        if "|" in code or "enum " in code:
            types = {m[1] or m[2] for m in _LITERAL_TYPE.finditer(code)}
            choices = {m[1] for m in _TYPED_ARG.finditer(code) if m[2] in types or m[2].startswith("\x01")}
    for client in _CLIENT.finditer(code):
        base = _options(code, strings, client.start(2), bases).get("baseurl")
        if base:
            name = client[1]
            base, absolute = _http_url(base, bases)
            site = _Site("client", _path(base, bases) or "/", line(client.start()), name,
                         authority=_authority(base), absolute=absolute)
            yield site
            if re.search(rf"\bexport\s+default\s+{name}\b", code):
                yield site._replace(method="default")
            imports[name] = (posixpath.splitext(rel)[0], name)
    for binding in re.finditer(r'\b(?:app\.Run(?:Async)?|Urls\.Add|UseUrls)\s*\(\s*(\x01)', code):
        for url in strings[binding.start(1)].split(';'):
            if (authority := _authority(url.strip())) and authority[1] is not None:
                yield _Site("binding", "", line(binding.start()), authority=authority)
    for binding in re.finditer(r'\b(?:ListenAnyIP|ListenLocalhost|app\.listen)\s*\(\s*(\d{1,5})\s*[,)]', code):
        if 0 < int(binding[1]) <= 65535:
            host = "localhost" if binding[0].startswith("ListenLocalhost") else "*"
            yield _Site("binding", "", line(binding.start()), authority=(_host(host), int(binding[1])))
    groups = {}
    for group in _GROUP.finditer(code):
        parent = group[0].split("=", 1)[1].partition(".")[0].strip()
        base = strings.get(group.start(2), bases.get(group[2]))
        if base is not None:
            groups[group[1]] = groups.get(parent, "").rstrip("/") + "/" + base.lstrip("/")
    default_versions = () if rel.endswith(".cs") else None
    controllers = []
    for m in _CONTROLLER.finditer(code):
        prefix = strings.get(m.start(1), bases.get(m[1], "")).replace("[controller]", m[2].removesuffix("Controller"))
        versions, stop = default_versions, len(code)
        if default_versions is not None:
            body = code.find("{", m.end())
            stop = pairs.get(body, stop)
            start = max(code.rfind("}", 0, m.start()), code.rfind(";", 0, m.start())) + 1
            versions = tuple(v.removesuffix(".0") for attr in _API_VERSION.finditer(code, start, m.end())
                             if re.fullmatch(r"\d+(?:\.\d+)?", v := strings[attr.start(1)]))
        controllers.append((m.end(), stop, prefix, versions))

    def controller(pos):
        return next(((p, v) for start, stop, p, v in reversed(controllers) if start <= pos < stop),
                    ("", default_versions))

    for attr in re.finditer(rf"\[Http({_VERBS})(?:\(\s*\))?\s*\]", code, re.I):
        prefix, versions = controller(attr.start())
        if prefix and (path := _path(prefix, bases)):
            yield _Site("route", path, line(attr.start()), attr[1].upper(), api_versions=versions)
    for m in _CALL.finditer(code):
        owner, fn = m["owner"] or "", m["fn"].lower()
        if fn == "request" and locks:
            # TS non-null assertions and optional chaining separate the receiver
            # from the method in the generic HTTP call pattern.
            receiver = owner
            if not receiver and (prefix_match := re.search(r"(\w+)\s*!?\s*\??\.\s*$",
                                                          code[max(0, m.start() - 128):m.start()])):
                receiver = prefix_match[1]
            if receiver in locks:
                continue
        raw = strings.get(m.end() - 1, bases.get(m["arg"]))
        if raw is None and m["arg"] != "{":
            continue
        pos = line(m.start())
        if fn in {"on", "once", "subscribe", "subscribemessage", "addeventlistener",
                  "publish", "emit", "sendasync"}:
            if fn in {"publish", "subscribe"} and re.search(r"kafka|consumer|producer|channel|rabbit", owner, re.I):
                continue
            if fn == "addeventlistener" and not re.search(r"socket|ws", owner, re.I):
                continue
            if raw and _EVENT.fullmatch(raw):
                role = "send" if fn in {"publish", "emit", "sendasync"} else "receive"
                yield _Site(role, raw, pos)
            continue

        if m["decorator"] == "[" and fn == "route":
            continue  # [Route(...)] задаёт префикс контроллера, не отдельный GET
        route = (m["decorator"] == "@" or fn.startswith("map") or (fn.startswith("http") and not m["verb"])
                 or fn == "route"
                 or owner in groups or owner.lower() in {"app", "server", "fastify", "routes", "endpoints"}
                 or owner.lower().endswith("router"))
        prefix, versions = groups.get(owner, ""), default_versions
        if m["decorator"] and not owner:
            prefix, versions = controller(m.start())
        if m["decorator"] == "[" and raw and raw.startswith("/"):
            prefix = ""
        end = m.end()
        while raw and (addition := _CONCAT.match(code, end)):
            raw += strings.get(addition.start(1), bases.get(addition[1], "{param}"))
            end = addition.end()
        options = {}
        if m["arg"] == "{":
            if fn not in {"axios", "request", "route", "api"}:
                continue
            options = _options(code, strings, m.end() - 1, bases)
            raw, method = options.get("url", ""), options.get("method", "GET")
        elif m["verb"]:
            method = m["verb"]
        elif fn == "maphealthchecks":
            method = "GET"
        elif fn == "route":
            methods = re.match(r"\s*,\s*methods\s*=\s*\[\s*(\x01)", code[m.end():m.end() + 512])
            method = strings[m.end() + methods.start(1)] if methods else "GET"
        elif fn.endswith("fetch") or fn in {"axios", "request", "api", "authsnapshotread"}:
            opts = re.match(r"\s*,\s*(\{|\x01)", code[end:end + 512])
            method = "GET"
            if opts and opts[1] == "{":
                options = _options(code, strings, end + opts.start(1), bases)
                method = options.get("method", "GET")
            elif opts and re.fullmatch(_VERBS, raw, re.I):
                method, raw = raw, strings[end + opts.start(1)]
        else:
            if not route and not _HTTP_OWNER.search(owner) and owner not in imports:
                continue  # Map.get, кэш, словарь и т.п.
            method = re.sub(r"^(?:http|map)|(?:mapping|(?:asjson|fromjson|json|string|stream|bytearray)?async)$", "", fn)
        if not re.fullmatch(_VERBS, method, re.I):
            continue
        if not route:
            raw, absolute = _http_url(raw, bases)
        path = _path(raw, bases, prefix)
        if path:
            if route:
                yield _Site("route", path, pos, method.upper(), api_versions=versions)
                continue
            url = raw
            client = None
            if not absolute:
                if owner and fn in {"get", "delete", "head", "options", "post", "put", "patch"}:
                    config = _axios_config(code, end, fn)
                    if config is not None:
                        options = _options(code, strings, config, bases)
                if override := options.get("baseurl"):
                    url, absolute = _http_url(override, bases)
                    path = _path(raw, bases, _path(url, bases))
                elif owner or fn == "api":
                    client = imports.get(owner or fn)
            # Произвольный импортированный .get() может быть словарём, а не клиентом.
            role = "candidate" if client and owner and not _HTTP_OWNER.search(owner) else "call"
            yield _Site(role, path, pos, method.upper(), authority=_authority(url), client=client,
                        absolute=absolute, owner=owner,
                        path_expression=_dynamic_path(raw, choices) if "${" in raw else "")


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


_JSX_TOKEN = re.compile(r"</?(?:[A-Za-z_$][\w.$:-]*)?(?=[\s/>])|/?>|[{}()]")


def _jsx_brackets(code):
    """Skip punctuation in JSX children, not JS expressions inside {...}."""
    depth = 0
    tags, pending = [], []
    closing = set(re.findall(r"</([\w.$:-]*)\s*>", code))
    for token in _JSX_TOKEN.finditer(code):
        value = token[0]
        if value.startswith("<"):
            if value.startswith("</"):
                pending.append((depth, True))
            elif value == "<" and code[token.end():token.end()+1] != ">":
                continue
            elif value[1:] in closing:
                pending.append((depth, False))
        elif value in (">", "/>"):
            if pending and pending[-1][0] == depth:
                if pending.pop()[1]:
                    if tags and tags[-1] == depth:
                        tags.pop()
                elif value == ">":
                    tags.append(depth)
        else:
            if value == "{":
                depth += 1
            elif value == "}":
                depth -= 1
            elif tags and tags[-1] == depth and (not pending or pending[-1][0] != depth):
                continue
            yield token


_READ_CONTEXT = re.compile(r"\bclass\s+(\w+)Read(?:Only)?DbContext\b[^;{}]{0,512}:\s*DbContext\b")


def _ef_tables(code, strings, pairs, line):
    """Explicit schema-qualified mappings only, scoped to the EF context or builder."""
    from ._field_lineage import _BUILDER, _TO_TABLE

    for role, pattern in (("ef_read", _READ_CONTEXT), ("ef_table", _BUILDER)):
        for scope in pattern.finditer(code):
            brace = code.find("{", scope.end(), scope.end() + 128)
            if brace not in pairs:
                continue
            for match in _TO_TABLE.finditer(code, brace, pairs[brace]):
                table = strings[match.start(1)]
                schema = strings.get(match.start(2), "")
                if not (_DESTINATION.fullmatch(table) and _DESTINATION.fullmatch(schema)):
                    continue
                if role == "ef_read" and scope[1].lower() != schema.lower().replace("_", ""):
                    continue
                yield _Site(role, table, line(match.start()), schema)


def _extract(rel: str, text: str) -> tuple[_Site, ...]:
    strings = {}
    code = _mask(rel, text.replace("\x01", " "), strings)
    breaks = [m.start() for m in re.finditer("\n", text)]

    def line(pos):
        return bisect_right(breaks, pos) + 1

    sites = list(_brokers(code, strings, line))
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
    brackets = _jsx_brackets(code) if rel.endswith((".tsx", ".jsx")) and "</" in code else re.finditer(r"[{}()]", code)
    for bracket in brackets:
        if bracket[0] in "{(":
            stack.append(bracket.start())
        elif stack and code[stack[-1]] == ("{" if bracket[0] == "}" else "("):
            pairs[stack.pop()] = bracket.start()
        elif rel.endswith((".cs", ".ts", ".js", ".tsx")):
            sites.append(_Site("invalid", "", line(bracket.start())))
            break
    if stack and rel.endswith((".cs", ".ts", ".js", ".tsx")):
        sites.append(_Site("invalid", "", line(stack[0])))
    sites.extend(_calls(rel, code, strings, pairs, line))
    if rel.endswith(".cs") and "ToTable" in code and not common.is_test_path(rel):
        sites.extend(_ef_tables(code, strings, pairs, line))
    if rel.endswith(_SCRIPT):
        from ._spa import evidence
        sites.extend(evidence(_Site, rel, code, strings, pairs, line, sites))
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
        self.clients = {}
        self.invalid = set()
        self.errors = set()

    @property
    def partial(self):
        return bool(self.errors)

    def resolved_sources(self):
        # Разрешаем относительный импорт после обхода: порядок файлов и кэш отдельных
        # модулей не должны влиять на вызовы после изменения client.ts.
        for site, address in self.sources:
            if site.client:
                base = self.clients.get(site.client)
                if base:
                    site = site._replace(role="call", name=base.name.rstrip("/") + site.name,
                                         authority=base.authority, absolute=base.absolute)
                elif site.role == "candidate":
                    continue
            yield site, address

    def add(self, rel, sites):
        self.files[rel] = sites
        if any(site.role == "invalid" for site in sites):
            self.invalid.add(rel)
        for site in sites:
            address = _Location(self.project, rel, site.line)
            if site.role in {"call", "candidate", "send", "use"} or site.role in _BROKERS:
                self.sources.append((site, address))
            elif site.role == "client":
                self.clients[posixpath.splitext(rel)[0], site.method] = site
            elif site.role == "route":
                aspnet = site.api_versions is not None
                parts = (site.name.casefold() if aspnet else site.name).split("/")
                version = parts.index("v{version}") if "v{version}" in parts else None
                mask = tuple(i for i, part in enumerate(parts) if not part.startswith("{") and i != version)
                key = tuple(parts[i] for i in mask)
                self.routes[site.method, len(parts)][mask, aspnet, version][key].append((site, address))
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
        index.errors.add("invalid_root")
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
                    index.errors.add("unreadable_ignore_file")
                    return index
                index.watch[root / name] = _signature(st)
                index.patterns.extend(p for raw in text.splitlines() if (p := common.parse_ignore_line(raw)))
                break
            _walk(root, parent, "", index)
        finally:
            os.close(parent)
    except OSError:
        index.errors.add("scan_error")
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
                index.errors.add("scan_limit")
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
                index.errors.add("scan_error")


def _routes_for(index, site):
    # У всех /api/users/:id и /api/orders/:id одна маска. Смотрим по ключу
    # статических сегментов, а не сравниваем каждый вызов с каждым маршрутом.
    parts = site.name.split("/")
    matches = []
    best = -1
    folded = None
    for (mask, aspnet, version), by_path in index.get((site.method, len(parts)), {}).items():
        if len(mask) < best:
            continue
        if aspnet and folded is None:
            folded = site.name.casefold().split("/")
        values = folded if aspnet else parts
        found = by_path.get(tuple(values[i] for i in mask))
        if not found:
            continue
        if version is not None:
            number = _VERSION.fullmatch(values[version])
            if not number:
                continue
            value = number[1].removesuffix(".0")
            found = [item for item in found if not item[0].api_versions or value in item[0].api_versions]
        if not aspnet and any(route.name.endswith("/{id:guid}") for route, _ in found):
            if not parts[-1].startswith("{") and not _GUID.fullmatch(parts[-1]):
                found = [item for item in found if not item[0].name.endswith("/{id:guid}")]
        if found:
            if len(mask) > best:  # /users/me предпочтительнее /users/:id
                best = len(mask)
                matches.clear()
            matches.extend(found)
    return matches


def _candidates(indexes, site):
    if site.role == "call":
        if site.path_expression == "prefix":
            return "http", []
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
    for site, source in (item for index in indexes for item in index.resolved_sources()):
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
                if not (relation == "http" and pattern and
                        (pattern in _PARAM.sub("{}", contract.casefold())
                         or pattern in _PARAM.sub("{}", f"{site.method} {site.name}".casefold()))):
                    continue
            if len(candidates) > 1 and relation in {"http", "dto"}:
                details += f", кандидатов: {len(candidates)}"
                score -= 0.15
            yield dict(relation=relation, contract=contract, details=details, confidence=round(score, 2),
                       source=source._asdict(), target=target._asdict())


def links(roots: dict[str, Path], query: str = "") -> list[dict]:
    """HTTP вызов → маршрут, WS и брокеры → подписка, использование DTO → объявление.

    По явному пути возвращаем также несвязанные HTTP-маршруты (kind=provider, source=None).
    roots — уже выбранные вызывающим кодом проекты реестра. Все пути в результате
    относительные, строки с единицы. Ни реестр, ни соседние проекты не сканируются.
    """
    indexes = [_index(project, root) for project, root in roots.items()]
    rows = list(_edges(indexes, query))
    needle = query.strip().casefold()
    # Явный поиск HTTP-пути показывает и обработчики без видимых потребителей.
    # Они не должны становиться рёбрами графа или выдуманными вызовами.
    if "/" in needle:
        linked = {(r["contract"], *r["target"].values()) for r in rows if r["relation"] == "http"}
        providers = (item for index in indexes for variants in index.routes.values()
                     for paths in variants.values() for entries in paths.values() for item in entries)
        for site, loc in providers:
            contract = f"{site.method} {site.name}"
            if needle in contract.casefold() and (contract, *loc) not in linked:
                rows.append(dict(relation="http", kind="provider", contract=contract, source=None,
                                 target=loc._asdict(), confidence=0.8,
                                 details="Маршрут; вызов в выбранных проектах не найден"))
    rows.sort(key=lambda r: (-r["confidence"], r["contract"],
                             *(r["source"] or {}).values(), *r["target"].values()))
    return rows
