"""Признаки одного объявления. В ответ попадают числа и имена вызовов, не тела и литералы."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
import re
import textwrap
import warnings

from . import dupes, ranking, review_graph


@dataclass(frozen=True, eq=False)
class Features:
    tokens: frozenset
    shape: frozenset
    ast_shape: frozenset
    calls: frozenset
    signature: tuple | None
    intent: frozenset
    short: bool
    idiom: bool


# Типы узлов и направление операторов сохраняются; имена переменных не влияют на AST.
def _python(code):
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        tree = ast.parse(textwrap.dedent(code))
    if not tree.body or not isinstance(tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return None
    node = tree.body[0]
    if isinstance(node, ast.ClassDef):
        signature = ('class', *(ast.dump(n) for n in node.bases))
    else:
        args = node.args
        signature = (type(node).__name__, len(args.posonlyargs), len(args.args), len(args.kwonlyargs),
                     bool(args.vararg), bool(args.kwarg), len(args.defaults),
                     tuple(ast.dump(a.annotation) if a.annotation else '' for a in
                           (*args.posonlyargs, *args.args, *args.kwonlyargs)),
                     ast.dump(node.returns) if node.returns else '')
    if ast.get_docstring(node, clean=False) is not None:
        node.body.pop(0)
    body = ast.Module(body=node.body, type_ignores=[])
    calls, shape = set(), []
    for child in ast.walk(body):
        shape.append(type(child).__name__)
        if isinstance(child, ast.Call):
            if isinstance(child.func, ast.Name):
                calls.add(child.func.id)
            elif isinstance(child.func, ast.Attribute):
                calls.add(child.func.attr)
    return ast.unparse(body), signature, calls, dupes.shingles(' '.join(shape), 3)


_PARAMS = re.compile(r'\(([^()]*)\)')
_TRIVIAL = re.compile(r'(?:pass|return(?:\s+(?:[\w.]+|[\[\]{}]+|["\']{2}|(?:len|str|int|bool)\(\w+\)))?)\s*;?')
_NUMBER = re.compile(r'\b(\d+)')
_CONTROL = {'if', 'for', 'while', 'switch', 'case', 'catch', 'return', 'function', 'foreach'}


def _lexical(code, suffix):
    start = re.search(r'=>|\{|\)\s*(?:->[^:\n]+)?\s*:', code)
    header, body = (code[:start.start()], code[start.end():]) if start else ('', code)
    params = _PARAMS.search(header)
    signature = None
    if params:
        arg_types = []
        for arg in params[1].split(',') if params[1].strip() else ():
            arg = arg.partition('=')[0].strip()
            arg_types.append(arg.rpartition(' ')[0] if suffix == '.cs' else arg.partition(':')[2].strip())
        signature = (suffix, *arg_types)
    body = body.strip().removesuffix('};').removesuffix('}').strip() if start else body.strip()
    masked = review_graph._COMMENT_STRING.sub(' ', body)
    calls = set(review_graph._CALL.findall(masked)) - _CONTROL
    if suffix in {'.sh', '.bash', '.zsh'}:
        calls.update(re.findall(r'(?m)^\s*([a-zA-Z_][\w.-]*)\s', masked))
    return body, signature, calls, frozenset()


@lru_cache(maxsize=512)
def features(name, suffix, code):
    """Ключ — именно текст объявления, не путь/mtime. Незавершённые правки допускают токенный разбор."""
    parsed = None
    if suffix == '.py':
        try:
            parsed = _python(code)
        except (SyntaxError, ValueError, RecursionError):
            pass
    body, signature, calls, ast_shape = parsed or _lexical(code, suffix)
    # Базовые шинглы игнорируют цифры. Не склеивать, например, разные таймауты.
    normalized = _NUMBER.sub(r'number\1', body)
    tokens = dupes.shingles(normalized)
    shape = dupes._shape(body)
    return Features(tokens, shape, ast_shape, frozenset(calls), signature,
                    frozenset(ranking._words(name)), len(tokens) < 8,
                    not tokens or bool(_TRIVIAL.fullmatch(body)))


@lru_cache(maxsize=2048)
def similarities(a, b):
    """Не кэшируем вывод: порог и явная оценка могут меняться после каждого вызова."""
    return (dupes.jaccard(a.tokens, b.tokens), dupes.jaccard(a.shape, b.shape),
            dupes.jaccard(a.ast_shape, b.ast_shape) if a.ast_shape and b.ast_shape else None,
            dupes.jaccard(a.calls, b.calls), dupes.jaccard(a.intent, b.intent),
            a.signature == b.signature if a.signature is not None and b.signature is not None else None)


def assess(a, b, *, threshold, neighbor=False, semantic=None, strong=False, distance=None):
    """Разные основания для копии, варианта и функционального аналога. Косинус сам по себе слаб."""
    if a.idiom or b.idiom:
        return None
    literal, shape, tree, calls, intent, signature = similarities(a, b)
    short = a.short or b.short
    # Одинаковый AST без совпадения имён вызовов часто означает всего лишь обёртку.
    structure = max(shape, (tree or 0.) * .8 if literal >= .12 or calls >= .5 else 0.)
    score = (.55 * max(literal, structure) + .20 * literal + .10 * calls
             + .10 * intent + .05 * (signature is True))
    if distance is not None and distance <= .10:
        score += .04
    if short and literal < .99 and (shape < .9 or (a.calls or b.calls) and not calls):
        score -= .16
    if neighbor and literal < .45 and shape < .8:
        score -= .15
    if literal >= .98 and signature is not False:
        group = 'duplicates'
    elif score >= threshold and (literal >= .22 or shape >= .65 or calls >= .5):
        group = 'divergent'
    elif (not neighbor and (not short or calls >= .5 or intent >= .5) and
          ((strong and (semantic is None or semantic >= .825))
           or (semantic is not None and semantic >= .86 and (calls or intent >= .33))
           or (calls >= .66 and (intent >= .25 or len(a.calls & b.calls) >= 2)))):
        group = 'analogues'
        score = max(score, .55 * (semantic or 0.) + .25 * calls + .20 * intent)
    else:
        return None
    reasons = [key for key, active in (
        ('literal_body', literal >= .98), ('shared_tokens', .22 <= literal < .98),
        ('normalized_shape', shape >= .65), ('python_ast', (tree or 0.) >= .75),
        ('signature', signature), ('shared_calls', calls), ('related_names', intent >= .33),
        ('semantic_leader', strong), ('near_vector', distance is not None and distance <= .10),
    ) if active]
    return group, {'score': round(min(score, 1.), 4), 'reasons': reasons, 'jaccard': round(literal, 5),
                   'shape': round(shape, 4), 'ast': round(tree, 4) if tree is not None else None,
                   'signature_match': signature, 'shared_calls': sorted(a.calls & b.calls)[:8],
                   'call_overlap': round(calls, 4), 'name_overlap': round(intent, 4),
                   'short': short, 'neighbor': neighbor,
                   'similar': round(1 - distance, 4) if distance is not None else None,
                   'find_existing': round(semantic, 4) if semantic is not None else None}
