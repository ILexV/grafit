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

from . import nav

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
    def __init__(self, question):
        raw = re.findall(r'\w+', question)
        self.identifiers = {w.lower() for w in raw if w.isascii() and len(w) >= 2
                            and (len(raw) == 1 or '_' in w or _CAMEL.search(w))}
        self.identifiers.update(w.lower() for w in re.findall(r'\b([a-zA-Z_]\w+)\(', question))
        self.alias = {}
        for word in dict.fromkeys(_words(question)):
            if word in _STOP:
                continue
            terms = _translations(word)
            for term in [word, *terms]:
                self.alias.setdefault(term, terms[0])
        self.concepts = set(self.alias.values())
        self.lexical = list(dict.fromkeys([*sorted(self.identifiers), *self.alias]))[:48]
        self.actions = self.concepts & _ACTION
        self.wants_type = bool(self.concepts & {'type', 'class', 'interface', 'constructor'})

    def _matches(self, words):
        for word in words:
            term = self.alias.get(word)
            if term is None and 'а' <= word[0] <= 'я':
                term = self.alias.get(_translations(word)[0])
            if term:
                yield term

    def analyze(self, row):
        label = nav._norm(row[1])
        exact = label in self.identifiers
        body = body_text(row[1], row[3], row[6]).lstrip()
        words = list(_words(body))
        freq = Counter(self._matches(words))
        name = set(self._matches(_words(row[1])))
        path = set(self._matches(_words(row[3] or '')))
        auxiliary = (row[2] == 'code' and not self.wants_type and not exact
                     and bool(_CTOR.match(label) or _DECL.match(body)))
        implementation = (row[2] == 'code' and not auxiliary and
                          bool(_IMPLEMENTATION.match(body) or
                               (row[1].endswith(')') and ('{' in body or '=>' in body))))
        return Evidence(name, name | freq.keys(), path, freq, len(words), exact, auxiliary, implementation)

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
            if e.path - e.hits:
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
