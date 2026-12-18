"""Проверки границ задачи: наружу уходят номера строк и свидетельства из diff, не текст ТЗ."""
from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path
import re

from . import common


_MAX_DOCUMENT = 128 * 1024
_REFERENCE = re.compile(r"(?<![\w./-])(?:[\w@.-]+/)*[\w@-][\w@.-]*\.[A-Za-z0-9]{1,10}(?![\w/-])")
_CRITERION = re.compile(r"^\s*(?:[-*+]\s+\[[ xX]\]|(?:[-*+]\s+|#{1,6}\s*)?\**(?:AC|АК)[- #.]?\d+)", re.I)


def _document(root: Path, name: str, suffix: str) -> list[str]:
    path = common.source_path(root, name) if (name.isprintable() and not name.startswith(("/", ":"))
                                            and "\\" not in name and Path(name).as_posix() == name
                                            and name.endswith(suffix)) else None
    try:
        if path and path.is_file():
            with path.open("rb") as stream:
                data = stream.read(_MAX_DOCUMENT + 1)
            if len(data) <= _MAX_DOCUMENT and b"\0" not in data:
                return data.decode("utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        pass
    raise ValueError(f"Нужен безопасный относительный путь к файлу {suffix} в UTF-8 до 128 КиБ")


def _matches(path: str, pattern: str) -> bool:
    # * действует в сегменте, ** — ноль или больше сегментов. Без экспоненциального backtracking.
    parts = path.split("/")
    positions = {0}
    for token in pattern.split("/"):
        if token == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], token)}
        if not positions:
            return False
    return len(parts) in positions


def _rules(lines: list[str]) -> tuple[list, list]:
    allow, deny = [], []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        target = deny if line.startswith("!") else allow
        pattern = line.removeprefix("!").strip().removeprefix("./")
        if (not pattern or len(pattern) > 512 or pattern.startswith("/") or ".." in pattern.split("/")
                or "\\" in pattern or len(allow) + len(deny) >= 256):
            raise ValueError("Некорректная маска scope или больше 256 правил")
        target.append(pattern + "**" if pattern.endswith("/") else pattern)
    if not allow:
        raise ValueError("В scope нужна хотя бы одна разрешающая маска")
    return allow, deny


def _evidence(lines: list[str], page: set, items: list) -> dict:
    names = {s["label"] for f in items for s in f["symbols"]}
    mentioned, criteria, references = set(), [], set()
    acceptance = False
    extensions = common.CODE_EXTENSIONS | {".md", ".txt", ".yaml", ".yml", ".toml", ".sql", ".css", ".html"}
    for number, line in enumerate(lines, 1):
        if line.lstrip().startswith("#"):
            acceptance = bool(re.search(r"критерии при[её]мки|acceptance criteria", line, re.I))
        paths = {m[0] for m in _REFERENCE.finditer(line) if not common.is_sensitive(m[0])
                 and (m[0] in page or "/" in m[0] or Path(m[0]).suffix in extensions)}
        references.update(paths)
        matched = paths & page
        mentioned.update(matched)
        if _CRITERION.match(line) or (acceptance and re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", line)):
            symbols = names.intersection(re.findall(r"[\w$]+", line))
            criteria.append({"line": number, "files": sorted(matched)[:20], "symbols": sorted(symbols)[:20],
                             "status": "evidence_only" if matched or symbols else "needs_review"})
    return {"matched_files": sorted(mentioned), "reference_count": len(references),
            "criteria": criteria[:100], "criteria_total": len(criteria), "truncated": len(criteria) > 100,
            "status": "needs_review", "note": "Совпадения путей и имён на странице не доказывают выполнение критериев."}


def check(root: Path, scope: str, spec: str, page: list[str], items: list, changes: dict,
          signatures: list, cycles: list) -> tuple[dict, list]:
    report = {"scope": None, "spec": None}
    risks = {sf: [] for sf in page}
    if scope:
        allow, deny = _rules(_document(root, scope, ".txt"))
        violations = []
        for sf in page:
            if any(_matches(sf, pattern) for pattern in deny):
                risks[sf].append("denied")
            elif not any(_matches(sf, pattern) for pattern in allow):
                risks[sf].append("outside_scope")
            if risks[sf]:
                violations.append(sf)
        report["scope"] = {"violations": violations, "checked": len(page),
                           "note": "Только видимые пути этой страницы. Запрет ! имеет приоритет."}
    if spec:
        evidence = _evidence(_document(root, spec, ".md"), set(page), items)
        report["spec"] = evidence
        if evidence["reference_count"]:
            for sf in page:
                if sf not in evidence["matched_files"] and sf not in (scope, spec):
                    risks[sf].append("not_mentioned_in_spec")
    for sf in page:
        if changes[sf] == "D":
            risks[sf].append("deleted_test" if common.is_test_path(sf) else "deleted_file")
        if (Path(sf).name in {"package.json", "pyproject.toml", "requirements.txt", "Dockerfile", "Makefile"}
                or sf.endswith((".lock", "-lock.json", "-lock.yaml", ".csproj", ".sql"))
                or sf.startswith((".github/workflows/", "migrations/"))):
            risks[sf].append("build_or_data_change")
    for entry in signatures:
        if entry["unchanged_consumers"] and "unchanged_consumers" not in risks[entry["sf"]]:
            risks[entry["sf"]].append("unchanged_consumers")
    for sf in {name for cycle in cycles for name in cycle} & risks.keys():
        risks[sf].append("new_cycle")
    return report, [{"sf": sf, "reasons": reasons} for sf, reasons in risks.items() if reasons]
