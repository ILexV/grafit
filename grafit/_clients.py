"""Правим только одну запись MCP. Соседние настройки не попадают в preview."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import common

FILES = {"claude": ".mcp.json", "omp": ".omp/mcp.json",
         "opencode": "opencode.json", "codex": ".codex/config.toml"}


def read(root: Path, name: str) -> str:
    path = common.source_path(root, name)
    if path is None or (root / name).is_symlink():
        raise ValueError(f"{name}: путь вне проекта или ссылка")
    if not path.exists():
        return ""
    if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 2 << 20:
        raise ValueError(f"{name}: нужен обычный файл до 2 МиБ, без ссылок")
    return path.read_bytes().decode("utf-8")


def filename(root: Path, client: str) -> str:
    if client not in FILES:
        raise ValueError("Неизвестный MCP-клиент")
    if client == "opencode" and (root / "opencode.jsonc").exists():
        return "opencode.jsonc"
    return FILES[client]


# Удаляем комментарии JSONC и завершающие запятые только в копии для разбора.
# Смещения сохраняются: пользовательское форматирование и комментарии остаются на месте.
_JSONC = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*|/\*.*?\*/', re.S)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("повторяющийся ключ")
    return result


def _member(text: str, pos: int, key: str) -> tuple[int, int, int] | None:
    """Начало ключа, начало и конец значения в проверенном JSON-объекте."""
    decoder = json.JSONDecoder()
    while True:
        start = re.compile(r"[\s,{]*").match(text, pos).end()
        if text[start] == "}":
            return None
        name, colon = decoder.raw_decode(text, start)
        value = re.compile(r"\s*:\s*").match(text, colon).end()
        _, pos = decoder.raw_decode(text, value)
        if name == key:
            return start, value, pos


def _json(text: str, jsonc: bool):
    clean = text
    if jsonc:
        clean = _JSONC.sub(lambda m: m[0] if m[0].startswith('"') else ' ' * len(m[0]), text)
        clean = re.sub(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])',
                       lambda m: ' ' if m[0] == ',' else m[0], clean)
    return json.loads(clean, object_pairs_hook=_unique), clean


def _change_json(text: str, clean: str, data: dict, section: str, server: dict, remove: bool) -> str:
    field = _member(clean, 0, section)
    if remove:
        start, _, end = _member(clean, field[1], "grafit")
        # Удаляем только одну запятую. У последнего элемента JSONC она может быть
        # завершающей и уже заменена пробелом в clean.
        after = _JSONC.sub(lambda m: ' ' * len(m[0]) if m[0].startswith('/') else m[0], text[end:])
        comma = re.match(r"\s*,", after)
        if comma:
            pos = end + comma.end() - 1
            return text[:start] + text[end:pos] + text[pos + 1:]
        pos = len(clean[:start].rstrip()) - 1
        prefix = text[:pos] + text[pos + 1:start] if clean[pos] == ',' else text[:start]
        return prefix + text[end:]
    offset = (field[1] if field else clean.index('{')) + 1
    key, value = ("grafit", server) if field else (section, {"grafit": server})
    item = json.dumps(key) + ': ' + json.dumps(value, ensure_ascii=False)
    newline = '\r\n' if '\r\n' in text else '\n'
    suffix = ',' if (data[section] if field else data) else newline
    return text[:offset] + newline + ('    ' if field else '  ') + item + suffix + text[offset:]


def change(name: str, text: str, client: str, remove: bool, owned: bool) -> tuple[str, bool, str, str]:
    """Обновлённый документ, наличие записи, безопасный preview и возможный конфликт."""
    toml = client == "codex"
    section = "mcp_servers" if toml else "mcp" if client == "opencode" else "mcpServers"
    server = ({"type": "local", "command": ["grafit", "mcp"], "enabled": True}
              if client == "opencode" else {"command": "grafit", "args": ["mcp"]})
    if toml:
        import tomlkit
        from tomlkit.exceptions import TOMLKitError
        try:
            data = tomlkit.parse(text)
        except TOMLKitError:
            raise ValueError(f"{name}: некорректный TOML") from None
    else:
        raw = text or '{}\n'
        try:
            data, clean = _json(raw, client == 'opencode')
        except (ValueError, RecursionError):
            raise ValueError(f"{name}: некорректный JSON или дубли ключей") from None
    if not isinstance(data, dict) or not isinstance(data.get(section, {}), dict):
        raise ValueError(f"{name}: нужен объект {section}")
    servers = data.get(section, {})
    exists = 'grafit' in servers
    if exists:
        if servers['grafit'] != server:
            return text, True, '', f"{name}: сохранена пользовательская запись grafit"
        if not remove or not owned:
            return text, True, '', ''
    elif remove:
        return text, False, '', ''
    if toml:
        if remove:
            del servers['grafit']
        elif section in data:
            servers['grafit'] = server
        else:
            data[section] = {'grafit': server}
        changed = tomlkit.dumps(data)
        entry = tomlkit.dumps({section: {'grafit': server}})
    else:
        changed = _change_json(raw, clean, data, section, server, remove)
        expected = data.setdefault(section, {})
        if remove:
            del expected['grafit']
        else:
            expected['grafit'] = server
        if _json(changed, client == 'opencode')[0] != data:
            raise ValueError(f"{name}: изменение затронуло другие настройки")
        entry = json.dumps({section: {'grafit': server}}, ensure_ascii=False)
    sign = '- ' if remove else '+ '
    return changed, exists, name + '\n' + '\n'.join(sign + line for line in entry.splitlines()), ''
