"""Реестр задаёт оператор при запуске, никогда не аргументы модели."""
from __future__ import annotations

import json
from pathlib import Path
import re

from . import common


def load(filename: str, projects: list[str]) -> dict[str, Path]:
    """Поддержать projects.json оркестратора: {projects: [{id, path}, …]}."""
    path = Path(filename).expanduser().absolute()
    if (path.suffix != '.json' or common.is_sensitive(path.name) or path.is_symlink()
            or not path.is_file() or path.stat().st_size > 1 << 20):
        raise ValueError('Нужен обычный файл проектов JSON до 1 МиБ')
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not isinstance(data.get('projects'), list):
        raise ValueError('Нужен список projects с id и path')
    paths = {}
    for item in data['projects']:
        if not isinstance(item, dict):
            raise ValueError('Некорректная запись projects')
        name, value = item.get('id'), item.get('path')
        if (not isinstance(name, str) or not re.fullmatch(r'[\w.-]+', name) or name in paths
                or not isinstance(value, str) or not value.strip()):
            raise ValueError('Нужны уникальные id и пути проектов')
        paths[name] = value
    roots = {}
    for name in projects:
        if name not in paths:
            raise ValueError('Запрошен проект вне реестра оркестратора')
        root = (path.parent / Path(paths[name]).expanduser()).resolve()
        if (not root.is_dir() or root in (Path(root.anchor), Path.home()) or root in roots.values()
                or common.is_sensitive(str(root))):
            raise ValueError('Нужны разные доступные каталоги проектов')
        roots[name] = root
    return roots
