"""Локальный реранкер поверх кандидатов индексов. Не требует модели или переиндексации.

Считаем BM25 на пуле запроса, не на всём графе. Одно понятие даёт один вклад в
покрытие, сколько бы его переводов ни встретилось в тексте. Путь и сообщество
не должны выдавать, например, любой символ из auth.ts за реализацию авторизации.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from fnmatch import fnmatchcase

from . import common, extractors, nav

# Префиксы покрывают падежи/спряжения. Первое слово — ключ понятия; дополнения
# нужны для разных соглашений об именовании в коде, не для подмены вектора запроса.
_RU = {
    'зум': 'zoom', 'масштаб': 'zoom scale', 'приближ': 'zoom',
    'паль': 'pinch gesture touch finger pointer', 'жест': 'gesture pinch touch pointer',
    'перетаск': 'drag pan', 'сдвиг': 'pan offset', 'прокрутк': 'scroll wheel',
    'схем': 'diagram schema', 'диаграм': 'diagram', 'архитектур': 'architecture',
    'изображен': 'image picture', 'картин': 'image picture', 'просмотр': 'viewer view',
    'окн': 'window dialog', 'кноп': 'button', 'экран': 'screen view', 'таблиц': 'table grid',
    'жд': 'wait waiting await awaiting ask asks', 'ожид': 'wait waiting await awaiting ask asks',
    'ответ': 'answer reply response input', 'вопрос': 'question ask asks prompt',
    'сообщен': 'message messages text', 'чат': 'chat conversation', 'агент': 'agent agents',
    'последн': 'last latest final', 'перв': 'first', 'сесси': 'session', 'статус': 'status state',
    'уведом': 'notification notify notice', 'подтвержд': 'confirm approval',
    'пользовател': 'user users', 'доступ': 'access permission', 'филиал': 'branch',
    'провер': 'check validate verify', 'разреш': 'permission allow', 'авторизац': 'auth authorization',
    'валидац': 'check validate verify', 'процесс': 'process', 'окружен': 'env environment',
    'переменн': 'variable variables var vars', 'ключ': 'key keys', 'скрипт': 'script',
    'установ': 'install installer installation', 'инсталл': 'install installer installation',
    'токен': 'token jwt', 'рол': 'role', 'парол': 'password', 'вход': 'login sign',
    'скач': 'download', 'загруз': 'load upload fetch', 'сохран': 'save store',
    'удал': 'delete remove', 'созда': 'create', 'добав': 'add append', 'обнов': 'update refresh',
    'прочит': 'read get', 'чтен': 'read get', 'запис': 'write record', 'поиск': 'search find',
    'отправ': 'send submit', 'получ': 'get fetch', 'выгруз': 'export download',
    'файл': 'file files', 'браузер': 'browser', 'сервер': 'server', 'хранилищ': 'storage store',
    'локальн': 'local', 'ссыл': 'link href url', 'безопас': 'safe secure',
    'ошиб': 'error failure', 'запрос': 'request query', 'обработ': 'handle handler process',
    'маршрут': 'route router', 'очеред': 'queue', 'событ': 'event', 'подпис': 'subscribe',
    'массив': 'array list', 'строк': 'string strings', 'значен': 'value', 'свойств': 'property',
    'размер': 'size', 'пуст': 'empty blank', 'пробел': 'space trim', 'обязател': 'required',
    'формат': 'format formatter', 'отформат': 'format formatter', 'сумм': 'amount sum',
    'денеж': 'money currency', 'рубл': 'rub ruble currency', 'числ': 'number count',
    'дат': 'date', 'месяц': 'month', 'год': 'year', 'день': 'day days', 'дней': 'day days',
    'врем': 'time', 'интервал': 'interval range', 'количеств': 'count', 'посчит': 'count calculate',
    'сравн': 'compare diff', 'тест': 'test tests', 'тип': 'type', 'интерфейс': 'interface',
    'конструктор': 'constructor', 'класс': 'class', 'функц': 'function', 'метод': 'method',
}
_RU_STEM = re.compile('|'.join(_RU))
_STOP = set(('где как что это для или при про чем чего мне мой моего его она они кто почему '
             'реализован реализовано реализована реализация работает найти понять код двумя '
             'the and for from how where what which does with this are').split())
# Глаголы/действия отличают «проверить доступ» от модели, в которой хранится permission.
_ACTION = set(('zoom pinch gesture drag pan scroll wait check download load save delete create add '
               'update read write search send export handle subscribe format count compare confirm').split())
_SCRIPT_LANGUAGES = {'Bash', 'PowerShell', 'AWK', 'jq'}
_CAMEL = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
_WORD = re.compile(r'[^\W_]+')
_DECL = re.compile(r'^(?:(?:export|declare|default|public|private|internal|sealed|abstract)\s+)*'
                   r'(interface|type|enum|class|struct|record)\s+', re.I)
_CTOR = re.compile(r'^(?:constructor|__init__|__new__|ctor)$', re.I)
_IMPLEMENTATION = re.compile(r'^(?:(?:export|default|async|public|private|static)\s+)*'
                             r'(?:(?:function|def|func|fn)\s|(?:const|let)\s+\w+[^\n]*=>)')


def _words(text):
    for word in _WORD.findall(_CAMEL.sub(' ', text)):
        if len(word) >= 3:
            yield word.lower().replace('ё', 'е')


def _translations(word):
    stem = _RU_STEM.match(word)
    return _RU[stem[0]].split() if stem else [word]


# Отрицание произвольного глагола («не работает вход») не является фильтром.
_KINDS = {
    'tests': r'тест\w*|tests?|specs?', 'docs': r'док(?:и|ов|ументаци\w*)|docs?|documentation',
    'mobile': r'мобильн\w*(?:\s+клиент\w*)?|mobile(?:\s+client)?',
    'frontend': r'фронт(?:енд|энд)?\w*|front[- ]?end',
    'backend': r'б[еэ]к(?:енд|энд)?\w*|back[- ]?end',
    'generated': r'генер[иёе]\w*|сгенерированн\w*(?:\s+код\w*)?|generated(?:\s+code)?',
}
_NEGATIVE = re.compile(
    r'(?<!\S)(?:(?:(?:но|but)\s+)?(?:не|без|кроме|исключая|not|without|except|excluding)\s+|-)'
    r'(?P<value>' + '|'.join(_KINDS.values()) + r'|(?:path|label|text|kind):[^\s,;]+|'
    r'"[^"\n]+"|(?<=-)[a-zа-я_][\w./*?-]*)(?=$|[\s,;.!?])', re.I)
_MOBILE = re.compile(r'(?:^|[/_.-])(?:mobile|android|ios|flutter|react-native)(?:$|[/_.-])')


def parse_filters(question, exclude):
    filters = []

    def add(value):
        value = value.strip().casefold().replace('\\', '/').removeprefix('kind:')
        for kind, pattern in _KINDS.items():
            if re.fullmatch(pattern, value):
                value = kind
                break
        if value:
            filters.append(value)

    for value in ([exclude] if isinstance(exclude, str) else exclude or ()):
        add(value)

    def strip(match):
        add(match['value'].strip('"'))
        return ''

    clean = _NEGATIVE.sub(strip, question)
    if clean != question:
        clean = re.sub(r'\b(?:и|and|or|или)$', '', clean.rstrip(' ,;\n\t'), flags=re.I).strip(' ,;\n\t')
    return clean, tuple(dict.fromkeys(filters))


def excluded(row, filters):
    path = (row[3] or '').casefold().replace('\\', '/')
    label = nav._norm(row[1])
    for item in filters:
        field, sep, value = item.partition(':')
        if item in _KINDS:
            if item == 'mobile':
                hit = _MOBILE.search(path)
            elif item == 'generated':
                hit = '.generated.' in path or '/generated/' in '/' + path or path.endswith('.g.cs')
            elif item in ('frontend', 'backend'):
                hit = common.layer_of(path) == item
            else:
                hit = common.kind_matches(path, row[2], item)
        elif sep and field in ('label', 'path'):
            target = label if field == 'label' else path
            hit = fnmatchcase(target, value) or (field == 'path' and path.startswith(value.rstrip('/') + '/'))
        elif sep and field == 'text':
            hit = value in body_text(row[1], row[3], row[6]).casefold()
        elif '*' in item or '?' in item:
            hit = fnmatchcase(path, item) or fnmatchcase(label, item)
        else:
            hit = item in path or item in label
        if hit:
            return True
    return False


_PY_FRAME = re.compile(r'File "([^"\n]+)", line (\d{1,9})(?:, in ([\w.]+))?')
_FRAME = re.compile(r'([\w./:\\@-]{1,512}\.[a-zA-Z0-9]{1,12}):(?:line\s*)?(\d{1,9})(?=[:)\s]|$)')
_METHOD = re.compile(r'\bat\s+(?:async\s+)?([\w.$<>]+)\s*\(')
_ERROR = re.compile(r'\b(\w*(?:Exception|Error|Failure))\b(?::\s*([^\n]{1,240}))?', re.I)
_THROW = re.compile(r'\b(?:throw|raise|panic|reject)\b', re.I)


def _trace(question):
    """Кадры от места сбоя к вызывающим. Пути только сравниваются с данными графа."""
    frames = []
    python = list(_PY_FRAME.finditer(question))
    for match in reversed(python[-12:]):
        frames.append(match.groups())
    for line in question.splitlines():
        if len(frames) >= 12:
            break
        if ':' in line and (match := _FRAME.search(line)):
            method = _METHOD.search(line)
            frames.append((*match.groups(), method[1] if method else ''))
    return [(p.casefold().replace('\\', '/'), int(n), (name or '').rsplit('.', 1)[-1].lower())
            for p, n, name in frames]


def _domain_groups(question, dictionary):
    """Синонимы симметричны, совпадает целая фраза, не подстрока другого слова."""
    tokens = set(re.findall(r'\w+', question.casefold()))
    for key, values in dictionary.items():
        forms = [key, *([values] if isinstance(values, str) else values)]
        if not any(set(re.findall(r'\w+', form.casefold())) <= tokens for form in forms):
            continue
        if any(form and re.search(r'(?<!\w)' + re.escape(form) + r'(?!\w)', question, re.I)
               for form in forms):
            yield forms


@dataclass
class Evidence:
    name: set
    hits: set
    path: set
    freq: Counter
    length: int
    exact: bool
    auxiliary: bool
    implementation: bool
    origin: float = 0.
    script_file: bool = False
    named_file: bool = False

    @property
    def body(self):
        return self.freq.keys()


def body_text(label, sf, text):
    """В node.text сначала имя, затем код, комментарии и UI, затем путь и метаданные."""
    text = (text or '').removeprefix((label or '') + ' | ')
    path = (sf or '').replace('/', ' ').replace('.', ' ')
    if path and (text == path or text.startswith(path + ' | ')):
        return ''
    return text.rsplit(' | ' + path, 1)[0] if path else text


class Query:
    def __init__(self, question, dictionary=None):
        self.frames = _trace(question)
        error = _ERROR.search(question)
        self.error = error[1].casefold() if error else ''
        self.message = (error[2] or '').strip().casefold() if error else ''
        self.groups = list(_domain_groups(question, dictionary or {}))
        self.files = {name for name in re.findall(r'(?<![\w.-])[\w.-]+\.\w+', question.casefold())
                      if extractors.language(name) or name[name.rfind('.'):] in common.CODE_EXTENSIONS}
        self.script_files = {name for name in self.files if extractors.language(name) in _SCRIPT_LANGUAGES}
        raw = re.findall(r'\w+', question)
        self.identifiers = {w.lower() for w in raw if w.isascii() and len(w) >= 2
                            and (len(raw) == 1 or '_' in w or _CAMEL.search(w))}
        self.identifiers.update(w.lower() for w in re.findall(r'\b([a-zA-Z_]\w+)\(', question))
        self.alias = {}
        self.domain = {}
        for group in self.groups:
            key = group[0].casefold()
            for form in group:
                self.domain[form.casefold()] = key
                for word in _words(form):
                    self.alias[word] = key
        self.identifiers.update(name for _, _, name in self.frames if name and name.isidentifier())
        for word in dict.fromkeys(_words(question)):
            if word in _STOP:
                continue
            terms = _translations(word)
            for term in [word, *terms]:
                self.alias.setdefault(term, terms[0])
        self.domain_keys = set(self.domain.values())
        self.concepts = set(self.alias.values()) | self.domain_keys
        domain_words = [w for w in self.domain if w.isidentifier()]
        self.lexical = list(dict.fromkeys([*sorted(self.identifiers), *domain_words, *self.alias]))[:48]
        self.actions = self.concepts & _ACTION
        self.wants_type = bool(self.concepts & {'type', 'class', 'interface', 'constructor'})

    def _matches(self, words):
        for word in words:
            term = self.alias.get(word)
            if term is None and 'а' <= word[0] <= 'я':
                term = self.alias.get(_translations(word)[0])
            if term:
                yield term

    def _origin(self, row, label, body):
        path = (row[3] or '').casefold().replace('\\', '/')
        score = 0.
        if self.frames and path:
            loc = re.findall(r'\d{1,9}', str(row[4]))
            for i, (file, line, name) in enumerate(self.frames):
                if not (('/' + file).endswith('/' + path) or ('/' + path).endswith('/' + file)):
                    continue
                start = int(loc[0]) if loc else 0
                if start and start <= line <= int(loc[-1]):
                    strength = 14. + 1 / (1 + line - start)
                elif name and label == name:
                    strength = 12.
                elif start and 0 < line - start < 80:
                    strength = 4. + 3 / (1 + line - start)
                else:
                    strength = 1.
                # В Python ближайший кадр последний; в остальных стеках — первый.
                # Точный адрес сбоя важнее того, насколько хорошо назван вызывающий код.
                priority = 6 / (1 + i * 3) if strength >= 12 else 0.
                score = max(score, strength + priority + (2. if label == name else 0.))
        if self.error:
            text = body.casefold()
            literal = len(self.message) >= 5 and self.message in text
            if self.error in text or literal:
                score += (5. if literal else 1.) + (6. if _THROW.search(text) else 0.)
        return score

    def analyze(self, row):
        label = nav._norm(row[1])
        exact = label in self.identifiers
        body = body_text(row[1], row[3], row[6]).lstrip()
        words = list(_words(body))
        freq = Counter(self._matches(words))
        # У параметров «функция.$1» имя владельца — не имя самого параметра.
        symbol = row[1].rsplit('.', 1)[-1] if row[0].startswith('safe:param:') else row[1]
        name = set(self._matches(_words(symbol)))
        sf = row[3] or ''
        path = set(self._matches(_words(sf)))
        if self.domain:
            if label in self.domain:
                name.add(self.domain[label])
            for word in re.findall(r'\w+', body.casefold()):
                if word in self.domain and len(word) < 3:
                    freq[self.domain[word]] += 1
        auxiliary = (row[2] == 'code' and not self.wants_type and not exact
                     and bool(_CTOR.match(label) or _DECL.match(body)))
        # У скриптов вместо исходника нередко только «Bash function [params: …]».
        script = (row[2] == 'code' and (row[1].endswith('()') or ' function' in body)
                  and extractors.language(sf) in _SCRIPT_LANGUAGES)
        implementation = (row[2] == 'code' and not auxiliary and
                          bool(script or _IMPLEMENTATION.match(body) or
                               (row[1].endswith(')') and ('{' in body or '=>' in body))))
        script_file = named_file = False
        if self.files or script:
            file = sf.replace('\\', '/').rsplit('/', 1)[-1].casefold()
            # У кода верхнего уровня нет имени функции. Поднимаем сам файл и
            # его обзор, но не все параметры и произвольные функции из него.
            if file in self.files:
                named_file = (row[1].casefold() in (file, file + ' script')
                              or (not row[0].startswith('safe:param:') and
                                  (exact or bool((name | freq.keys()) - self.actions - set(_words(file))))))
            elif script and not self.script_files and (exact or name - self.actions):
                script_file = file.rsplit('.', 1)[0] in self.alias
        origin = self._origin(row, label, body) if self.frames or self.error else 0.
        return Evidence(name, name | freq.keys(), path, freq, len(words), exact, auxiliary,
                        implementation, origin, script_file, named_file)

    def rerank(self, evidence, scores, reasons, links):
        """RRF уже в scores. Сигналы ограничены, чтобы редкое слово не вытеснило весь топ."""
        n = len(evidence)
        if not n:
            return
        avg = sum(e.length for e in evidence.values()) / n or 1.0
        df = Counter(word for e in evidence.values() for word in e.freq)
        idf = {word: math.log1p((n - f + .5) / (f + .5)) for word, f in df.items()}
        for nid, e in evidence.items():
            why = reasons[nid]
            score = scores[nid]
            # BM25(k1=1.2, b=.75), только по телу, без пути, сообщества и дублирующего label.
            norm = 1.2 * (.25 + .75 * e.length / avg)
            bm25 = sum(idf[w] * f * 2.2 / (f + norm) for w, f in e.freq.items())
            score += .65 * bm25 / (bm25 + 4)
            if e.exact:
                score += 4
                why.append('точное имя')
            elif e.name:
                score += .32 * min(2, len(e.name))
                why.append('имя: ' + ', '.join(sorted(e.name)))
            if e.body:
                why.append('тело (BM25): ' + ', '.join(sorted(e.body)[:5]))
            score += .85 * len(e.hits) / max(1, len(self.concepts))
            if self.actions & e.name:
                score += .42
                if e.name - self.actions:
                    score += .55  # в имени есть и действие, и его объект
            elif self.actions & e.body:
                score += .16
            elif self.actions:
                score *= .78
            if e.named_file:
                score += 2.5
                why.append('точное имя файла')
            elif e.script_file:
                score += .45
                why.append('имя скрипта')
            elif e.path - e.hits:
                score += .08
                why.append('путь: ' + ', '.join(sorted(e.path - e.hits)))
            if nid in links and e.hits:
                score += .12 * min(2, len(links[nid]))
                why.append('граф: ' + next(iter(links[nid].values())))
            if e.auxiliary:
                score *= .54
                why.append('объявление типа/конструктор')
            elif e.implementation and e.hits and self.actions:
                score += .18
                why.append('реализация')
            if e.origin:
                score += e.origin
                why.append('стек вызовов / место ошибки')
            if self.domain_keys and e.hits & self.domain_keys:
                why.append('словарь проекта')
            scores[nid] = score

    def supports(self, e, dist, bg):
        """Для сильного вывода о поведении нужны совпадения не только по теме."""
        if e.auxiliary or not e.hits:
            return False
        actions = self.actions - {'check'}  # проверка часто называется по предмету, без глагола
        if actions and not actions & e.hits:
            return False
        covered = 2 * len(e.hits)
        if covered > len(self.concepts) or (covered == len(self.concepts) and len(e.name) >= 2):
            return True
        return bool(e.name & actions and dist <= .14 and bg is not None and bg - dist >= .03)
