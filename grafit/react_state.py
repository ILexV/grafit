"""Лексический анализ React и Zustand. Не требует Node.js или зависимостей проекта.

Два этапа: области функций и обращения в каждом файле, затем связывание
импортов, селекторов и подписок. Состояние различаем до первого поля:
подписка на s.cart.items зависит от замены s.cart, но не s.profile.
"""
from __future__ import annotations

from collections import defaultdict
import posixpath
import re

_TOKEN = re.compile(r'''//[^\n]*|/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\])*(?:"|\Z)|
    '(?:\\.|[^'\\])*(?:'|\Z)|`(?:\\.|[^`\\])*(?:`|\Z)|
    [a-zA-Z_$][\w$]*|=>|\?\.|\.\.\.|\+\+|--|[+*/-]?=|\S''', re.S | re.X)
_ID = re.compile(r'[a-zA-Z_$][\w$]{0,127}\Z')
_HOOK = re.compile(r'use[A-Z\d]')
_FACTORY = {'create', 'createStore', 'createWithEqualityFn'}
_REACT = set('''useState useReducer useCallback useMemo useEffect useLayoutEffect useContext
    useRef useId useTransition useDeferredValue useSyncExternalStore useImperativeHandle
    useDebugValue useInsertionEffect useOptimistic useActionState'''.split())


def _module(sf):
    return posixpath.splitext(sf)[0].removesuffix('/index')


class _Unit:
    """Плоские токены с номерами строк и индексами парных скобок."""
    def __init__(self, text):
        self.t, self.lines, self.close = [], [], {}
        stack = []
        line, pos = 1, 0
        for match in _TOKEN.finditer(text):
            word = match[0]
            if word.startswith(('//', '/*')):
                continue
            line += text.count('\n', pos, match.start())
            pos = match.start()
            if word[0] in ('"', "'", '`'):
                word = word if self.t and self.t[-1] == 'from' and len(word) < 512 else '?'
            i = len(self.t)
            if i >= 120_000:
                break
            if word in ('(', '[', '{'):
                stack.append(i)
            elif word in (')', ']', '}') and stack:
                start = stack.pop()
                self.close[start] = i
                self.close[i] = start
            self.t.append(word if len(word) <= 512 else '?')
            self.lines.append(line)
        self.size = len(self.t)
        self.t.extend([''] * 6)

    def top(self, start, end):
        while start < end:
            yield start
            start = max(start, self.close.get(start, start)) + 1

    def props(self, brace):
        """Верхние поля объекта/деструктуризации, не ключи вложенных объектов."""
        t = self.t
        end = self.close.get(brace, brace)
        for i in self.top(brace + 1, end):
            if t[i - 1] in (',', '{') and _ID.fullmatch(t[i]) and t[i + 1] in (':', ',', '}', '(', '='):
                yield i

    def fields(self, start, end):
        """Поля аргумента селектора или функционального setState."""
        t = self.t
        if t[start] == '(':
            start += 1
        if t[start] == '{':
            return tuple(t[i] for i in self.props(start))
        if not _ID.fullmatch(t[start]):
            return ()
        return tuple(dict.fromkeys(t[i + 2] for i in range(start + 1, end)
                                   if t[i] == t[start] and t[i + 1] in ('.', '?.')
                                   and _ID.fullmatch(t[i + 2])))

    def setter(self, arg, end):
        t = self.t
        arrow = next((i for i in range(arg, min(end, arg + 40)) if t[i] == '=>'), None)
        obj = arg
        reads = ()
        if arrow is not None and t[arg] != '{':
            obj = arrow + 1
            reads = self.fields(arg, end)
            if t[obj] == '{':
                # Immer: set(s => { s.count++; s.enabled = true })
                param = t[arg + (t[arg] == '(')]
                writes = [t[i + 2] for i in range(obj + 1, end)
                          if t[i] == param and t[i + 1] == '.' and _ID.fullmatch(t[i + 2])
                          and t[i + 3] in ('=', '++', '--', '+=', '-=', '*=', '/=')]
                ret = next((i for i in self.top(obj + 1, end) if t[i] == 'return'), None)
                if ret is None:
                    return writes, reads
                obj = ret + 1
        while obj < end and t[obj] == '(':
            obj += 1
        return ([t[i] for i in self.props(obj)] if t[obj] == '{' else []), reads

    def declarations(self):
        """Имя, позиция объявления, начало аргументов, тело и конец функции или хранилища."""
        t = self.t
        for i in range(self.size):
            if t[i] == 'class' and _ID.fullmatch(t[i + 1]) and t[i + 2] == 'extends':
                base = i + 5 if t[i + 3] == 'React' and t[i + 4] == '.' else i + 3
                if t[base] in ('Component', 'PureComponent'):
                    body = next((p for p in range(base, min(base + 64, self.size)) if t[p] == '{'), None)
                    if body in self.close:
                        yield t[i + 1], i, i, body, self.close[body]
                continue
            if t[i] not in ('const', 'let', 'var', 'function') or not _ID.fullmatch(t[i + 1]):
                continue
            name = t[i + 1]
            j = i + 2
            function = t[i] == 'function'
            if not function:
                if t[j] == ':':
                    j = next((p for p in range(j, min(j + 64, self.size)) if t[p] in ('=', ';')), j)
                if t[j] != '=':
                    continue
                j += 1
                if t[j] in _FACTORY and t[j + 1] in ('<', '('):
                    opening = next((p for p in range(j, min(j + 80, self.size)) if t[p] == '('), None)
                    if opening is not None:
                        if t[opening + 1] == ')' and t[opening + 2] == '(':
                            opening += 2
                        if opening in self.close:
                            yield name, i, None, opening + 1, self.close[opening]
                    continue
                if t[j] == 'React' and t[j + 1] == '.':
                    j += 2
                if t[j] in ('memo', 'forwardRef') and t[j + 1] == '(':
                    j += 2
                j += t[j] == 'async'
                function = t[j] == 'function'
                if function:
                    j += 1 + (t[j + 1] != '(')
            if t[j] == '<':
                j = next((p for p in range(j, min(j + 64, self.size)) if t[p] == '('), j)
            args = j
            j = self.close.get(j, j) + 1
            if t[j] == ':':
                j = next((p for p in range(j, min(j + 48, self.size)) if t[p] in ('{', '=>', ';')), j)
            if not function and t[j] != '=>':
                continue
            j += not function
            if t[j] == '{' and j in self.close:
                end = self.close[j]
            elif not function:
                end = next((p for p in self.top(j, self.size)
                            if t[p] in (';', ',', '}', ')', 'const', 'export', 'function')), self.size)
            else:
                continue
            yield name, i, args, j, end


class Analyzer:
    def __init__(self, graph):
        self.g = graph
        self.symbols, self.imports = {}, {}
        self.unique = {}
        self.events = []
        self.components = set()
        self.hooks, self.subscribers, self.fields = defaultdict(set), defaultdict(set), defaultdict(set)

    def _imports(self, sf, u):
        t = u.t
        for i in range(u.size):
            if t[i] != 'from' or not t[i + 1].startswith(('"', "'")):
                continue
            path = t[i + 1][1:-1]
            if not re.fullmatch(r'[\w@./-]+', path):
                continue
            if path.startswith('.'):
                path = _module(posixpath.normpath(posixpath.join(posixpath.dirname(sf), path)))
            if t[i - 1] == '}' and i - 1 in u.close:
                for p in range(u.close[i - 1] + 1, i - 1):
                    if t[p - 1] in ('{', ',') and _ID.fullmatch(t[p]):
                        local = t[p + 2] if t[p + 1] == 'as' else t[p]
                        self.imports[sf, local] = path, t[p]
            elif t[i - 2] == 'import':
                self.imports[sf, t[i - 1]] = path, t[i - 1]

    def _register(self, sf, name, value):
        self.symbols[_module(sf), name] = value
        self.unique[name] = None if name in self.unique else value

    def _resolve(self, sf, name):
        key = self.imports.get((sf, name), (_module(sf), name))
        return self.symbols.get(key) or self.unique.get(key[1])

    def _field(self, store, field):
        ident, name, sf, line = store
        if not field:
            return ident
        target = self.g.node(f'frontend:state:{ident}:{field}', f'{name}.{field}', sf, line)
        self.g.link(ident, target, 'defines')
        self.fields[ident].add(target)
        return target

    def _write(self, owner, store, writes, reads):
        for name in writes or ('',):
            self.g.link(owner, self._field(store, name), 'writes_state')
        for name in reads:
            self.g.link(owner, self._field(store, name), 'reads_state')

    def _store(self, src, u, name, line, start, end):
        t = u.t
        arrow = next((i for i in range(start, min(start + 80, end)) if t[i] == '=>'), None)
        if arrow is None:
            return
        arg = u.close.get(arrow - 1, arrow - 2) + 1
        setter = t[arg]
        getter = t[arg + 2] if t[arg + 1] == ',' else ''
        if (not name.endswith('Store') and setter not in ('set', 'setState')
                and 'zustand' not in self.imports.get((src.sf, 'create'), ('',))[0]):
            return
        ident = src.symbol(name, line, 'store')
        store = ident, name, src.sf, line
        self._register(src.sf, name, ('store', store))
        obj = arrow + 1
        if t[obj] == '{':
            obj = next((i + 1 for i in u.top(obj + 1, end) if t[i] == 'return'), obj)
        if t[obj] == '(':
            obj += 1
        actions = {}
        if t[obj] == '{':
            for i in u.props(obj):
                actions[i] = self._field((*store[:3], u.lines[i]), t[i])
        owner = ident
        budget = (end - start) * 4
        for i in range(start, end):
            if i in actions:
                owner = actions[i]
            if t[i + 1] != '(' or t[i - 1] == '.' or not _ID.fullmatch(t[i]):
                continue
            if t[i] == setter and i + 1 in u.close:
                budget -= u.close[i + 1] - i
                if budget < 0:
                    break
                self._write(owner, store, *u.setter(i + 2, u.close[i + 1]))
            elif t[i] == getter and t[i + 3] == '.' and _ID.fullmatch(t[i + 4]):
                self.g.link(owner, self._field(store, t[i + 4]), 'reads_state')

    def add(self, src, text):
        if not re.search(r'\b(?:use[A-Z\d]\w*|create(?:Store|WithEqualityFn)?|setState|getState|subscribe|select\w+)\b|<[A-Za-z]', text):
            return
        u = _Unit(text)
        t, sf = u.t, src.sf
        self._imports(sf, u)
        owners = {}
        budget = u.size * 4
        for name, i, args, start, end in u.declarations():
            budget -= end - start
            if budget < 0:
                break
            line = u.lines[i]
            if args is None:
                self._store(src, u, name, line, start, end)
                continue
            hook = _HOOK.match(name)
            if hook or name[0].isupper() and any(t[k] == '<' or _HOOK.match(t[k]) for k in range(start, end)):
                kind = 'hook' if hook else 'component'
                owner = src.symbol(name, line, kind)
                self._register(sf, name, (kind, owner))
                if not hook:
                    self.components.add(owner)
                scope = (owner, name)
                for k in range(start, end):
                    owners[k] = scope
            elif fields := u.fields(args, end):
                definition = (sf, line, name, src.names.get((line, name)), src.file)
                self._register(sf, name, ('selector', (fields, definition)))
        setters = {}
        budget = u.size * 4
        for i in range(u.size):
            if len(self.events) >= 150_000 or budget < 0:
                break
            word = t[i]
            qualified = t[i - 1] == '.' and t[i - 2] == 'React'
            if (not _ID.fullmatch(word) or t[i - 1] == 'function'
                    or t[i - 1] == '.' and not qualified):
                continue
            scope = owners.get(i)
            if scope and t[i - 1] == '<' and word[0].isupper():
                self.events.append((sf, u.lines[i], scope[0], word, 'renders', (), ''))
                continue
            method = t[i + 2] if t[i + 1] == '.' else ''
            if method in ('getState', 'setState', 'subscribe'):
                opening = i + 3
            elif (_HOOK.match(word) or _HOOK.match(self.imports.get((sf, word), ('', ''))[1])
                  or scope and (scope[0], word) in setters):
                opening, method = i + 1, 'hook'
                if t[opening] == '<':
                    opening = next((p for p in range(opening, min(opening + 64, u.size))
                                    if t[p] == '(' and t[p - 1] == '>'), opening)
            else:
                continue
            if opening not in u.close or t[opening] != '(':
                continue
            owner = scope[0] if scope else src.owner(u.lines[i])
            if (owner, word) in setters:
                self.g.link(owner, setters[owner, word], 'writes_state')
                continue
            lhs = i - 2 if qualified else i
            if (scope and word in ('useState', 'useReducer') and lhs >= 6
                    and t[lhs - 2] == ']' and t[lhs - 6] == '['
                    and _ID.fullmatch(t[lhs - 5]) and _ID.fullmatch(t[lhs - 3])):
                state = self._field((owner, scope[1], sf, u.lines[i]), t[lhs - 5])
                setters[owner, t[lhs - 3]] = state
                self.g.link(owner, state, 'reads_state')
                self.subscribers[state].add(owner)
            end, arg = u.close[opening], opening + 1
            budget -= end - arg
            fields, selector = (), ''
            if method == 'setState':
                fields = u.setter(arg, end)
            elif method == 'getState' or method == 'hook' and arg == end:
                if t[end + 1] in ('.', '?.') and _ID.fullmatch(t[end + 2]):
                    fields = (t[end + 2],)
                elif t[i - 1] == '=' and t[i - 2] == '}' and i - 2 in u.close:
                    fields = tuple(t[p] for p in u.props(u.close[i - 2]))
                if method == 'hook' and fields:
                    method = 'whole'
            else:
                if (word == 'useStore' and self.imports.get((sf, word), ('',))[0] == 'zustand'
                        and _ID.fullmatch(t[arg]) and t[arg + 1] in (',', ')')):
                    word, arg = t[arg], arg + 2
                if t[arg] == 'useShallow' and t[arg + 1] == '(':
                    arg += 2
                if arg < end:
                    fields = u.fields(arg, end)
                    if _ID.fullmatch(t[arg]) and t[arg + 1] in (',', ')'):
                        selector = t[arg]
            self.events.append((sf, u.lines[i], owner, word, method, fields, selector))

    def finish(self):
        for sf, line, owner, name, method, fields, selector in self.events:
            result = self._resolve(sf, name)
            if method == 'renders':
                if result and result[0] == 'component':
                    self.g.link(owner, result[1], 'renders')
                continue
            if result and result[0] == 'hook' and method in ('hook', 'whole'):
                self.g.link(owner, result[1], 'uses_hook')
                self.hooks[result[1]].add(owner)
                continue
            if result and result[0] == 'store':
                store = result[1]
            elif not result and _HOOK.match(name) and name.endswith('Store'):
                module, original = self.imports.get((sf, name), (sf, name))
                ident = self.g.node(f'frontend:store:{module}:{original}', original, sf, line)
                store = ident, original, sf, line
            else:
                if method == 'hook' and name in _REACT:
                    hook = self.g.node(f'frontend:react:{name}', f'React.{name}', sf, line)
                    self.g.link(owner, hook, 'uses_hook')
                continue
            if method == 'setState':
                self._write(owner, store, *fields)
                continue
            if method != 'getState':
                self.g.link(owner, store[0], 'subscribes_to')
            if method == 'whole':
                self.subscribers[store[0]].add(owner)
            selector_id = None
            if selector:
                selected = self._resolve(sf, selector)
                if selected and selected[0] == 'selector':
                    fields, (path, start, label, selector_id, file_id) = selected[1]
                    if not selector_id:
                        selector_id = self.g.node(f'frontend:selector:{path}:{start}:{label}', label, path, start)
                        self.g.link(file_id, selector_id, 'contains')
                    self.g.link(owner, selector_id, 'calls_inferred')
            for name in fields or ('',):
                target = self._field(store, name)
                self.g.link(owner, target, 'reads_state')
                if method in ('hook', 'subscribe') and fields:
                    self.g.link(owner, target, 'selects_state')
                    self.g.link(selector_id, target, 'selects_state')
                if method == 'hook':
                    self.subscribers[target].add(owner)
        # getState и императивный subscribe сами по себе React не перерисовывают.
        # Идём только по вызовам хуков, не по произвольным рёбрам вызовов.
        budget = 180_000
        for target, listeners in self.subscribers.items():
            visited = set()
            queue = list(listeners)
            while queue:
                consumer = queue.pop()
                if consumer in visited:
                    continue
                visited.add(consumer)
                fields = self.fields.get(target, ()) if consumer in self.components else ()
                callers = self.hooks.get(consumer, ()) if consumer not in self.components else ()
                budget -= 1 + len(fields) + len(callers)
                if budget < 0:
                    return
                if consumer in self.components:
                    self.g.link(target, consumer, 'may_rerender')
                    for field in fields:
                        self.g.link(field, consumer, 'may_rerender')
                else:
                    queue.extend(callers)
