// Compiler API, не tsc/tsserver: только виртуальная ФС запроса. Не загружаем
// плагины, package.json, node_modules и файлы по ссылкам из исследуемого кода.
'use strict';
const fs = require('node:fs');
const path = require('node:path').posix;
const ts = require(process.argv[2]); // абсолютный путь к доверенной библиотеке

const options = {
  allowJs: true, checkJs: true, noEmit: true, noLib: true, types: [],
  target: ts.ScriptTarget.Latest, module: ts.ModuleKind.ESNext,
  moduleResolution: ts.ModuleResolutionKind.NodeJs, jsx: ts.JsxEmit.Preserve,
  moduleDetection: ts.ModuleDetectionKind?.Force,
};

// Только разрешение псевдонимов. Не просим парсер проекта искать extends,
// плагины, references и включённые glob'ами файлы на диске.
function settingsByDirectory(configs) {
  const overrides = new Map();
  for (const [rel, text] of configs) {
    const file = '/src/' + rel;
    const config = ts.parseConfigFileTextToJson(file, text).config?.compilerOptions;
    if (!config) continue;
    const dir = path.dirname(file);
    const settings = { ...options };
    if (typeof config.baseUrl === 'string') settings.baseUrl = path.resolve(dir, config.baseUrl);
    if (config.paths && typeof config.paths === 'object') {
      settings.paths = Object.fromEntries(Object.entries(config.paths).filter(([, list]) =>
        Array.isArray(list) && list.every(s => typeof s === 'string')));
      settings.pathsBasePath = dir;
    }
    if (settings.baseUrl || settings.paths) overrides.set(dir, settings);
  }
  return overrides;
}

// Один снимок на процесс. Метки graphify не принадлежат Program: после переиндексации
// того же текста идентификаторы могут стать другими. Не кэшируем вывод типизатора.
let previous;
function compile(sources, configs) {
  const roots = [...sources.keys()];
  const config = JSON.stringify(configs);
  // Добавление/удаление файла способно изменить даже удачное разрешение модуля
  // (например, появление ./x.ts рядом с ./x/index.ts). В этих случаях заново
  // разрешаем все импорты, но по-прежнему используем неизменённые деревья.
  let prior = previous?.program;
  const compatible = prior && config === previous.config && previous.roots.length === roots.length &&
    roots.every((p, i) => previous.roots[i] === p);
  if (compatible && roots.every(p => prior.getSourceFile(p)?.text === sources.get(p))) {
    return { program: prior, reused: roots.length };
  }
  const overrides = compatible ? previous.overrides : settingsByDirectory(configs);
  let reused = 0;
  const host = {
    getCurrentDirectory: () => '/src', getCanonicalFileName: p => p,
    useCaseSensitiveFileNames: () => true, getNewLine: () => '\n',
    getDefaultLibFileName: () => 'lib.d.ts', getDirectories: () => [],
    fileExists: p => sources.has(p), readFile: p => sources.get(p),
    getSourceFile(file, target, _onError, fresh) {
      const text = sources.get(file);
      if (text === undefined) return;
      const old = !fresh && prior?.getSourceFile(file);
      if (old && old.text === text) {
        reused++;
        return old;
      }
      return ts.createSourceFile(file, text, target, true);
    },
    resolveModuleNames(names, file) {
      let dir = path.dirname(file);
      while (dir !== '/' && !overrides.has(dir)) dir = path.dirname(dir);
      const settings = overrides.get(dir) || options;
      return names.map(name => ts.resolveModuleName(name, file, settings, host).resolvedModule);
    },
  };
  const program = ts.createProgram(roots, options, host, compatible ? prior : undefined);
  prior = undefined; // host не должен удерживать всю историю программ
  previous = { program, roots, config, overrides };
  return { program, reused };
}

const lineOf = (sf, pos) => sf.getLineAndCharacterOfPosition(pos).line + 1;
const unique = arr => arr?.length === 1 ? arr[0].id : undefined;
const textName = node => node?.name?.text;
const callbackWrappers = new Set(['useCallback', 'useMemo', 'memo', 'forwardRef']);
const handlers = new Set([...callbackWrappers, 'useEffect', 'useLayoutEffect', 'map', 'forEach',
  'filter', 'some', 'every', 'find', 'reduce', 'then', 'catch', 'finally', 'on', 'once',
  'addEventListener', 'setTimeout', 'setInterval', 'requestAnimationFrame']);
const callName = expr => expr?.name?.text ?? expr?.text;

// Имя стрелки — место присваивания, а не произвольный внешний callback.
function binding(fn) {
  if (!ts.isArrowFunction(fn) && !ts.isFunctionExpression(fn)) return fn;
  let parent = fn.parent;
  if (ts.isCallExpression(parent) && callbackWrappers.has(callName(parent.expression))) {
    parent = parent.parent;
  }
  return ts.isVariableDeclaration(parent) || ts.isPropertyDeclaration(parent) ||
    ts.isPropertyAssignment(parent) ? parent : fn;
}

// Сырые координаты: не превращать escape-последовательности в новые строки.
// Интерполяции маскируем, сохраняя переносы, без выполнения выражений.
function literal(node, sf) {
  const start = node.getStart(sf);
  if (!ts.isTemplateExpression(node)) return sf.text.slice(start + 1, node.end - 1);
  let text = sf.text.slice(start + 1, node.head.end - 2);
  let end = node.head.end;
  for (const { literal: tail } of node.templateSpans) {
    const pos = tail.getStart(sf);
    text += '?' + '\n'.repeat(lineOf(sf, pos) - lineOf(sf, end));
    text += sf.text.slice(pos + 1, tail.end - (tail.kind === ts.SyntaxKind.TemplateTail ? 1 : 2));
    end = tail.end;
  }
  return text;
}

function analyze({ files, configs, lib }) {
  const sources = new Map();
  if (lib) sources.set('/lib.es5.d.ts', lib);
  const labels = new Map();
  for (const [rel, source, nodes] of files) {
    const file = '/src/' + rel;
    sources.set(file, source);
    const byName = new Map();
    for (const [id, label, line] of nodes) {
      const name = label.trim().replace(/^\./, '').replace(/\(\)$/, '');
      if (!byName.has(name)) byName.set(name, []);
      byName.get(name).push({ id, line });
    }
    labels.set(file, byName);
  }
  const { program, reused } = compile(sources, configs);
  const checker = program.getTypeChecker();
  const ambiguousMembers = new Map();
  function graphId(decl) {
    const sf = decl.getSourceFile();
    const names = labels.get(sf.fileName);
    if (!names) return;
    const name = ts.isConstructorDeclaration(decl) ? 'constructor' : textName(decl);
    if (!name) return;
    const owner = textName(decl.parent);
    const qualified = owner && names.get(`${owner}.${name}`);
    const rows = qualified || names.get(name);
    if (rows) {
      // Даже один узел .save() в неполном графе может принадлежать другому классу.
      if (rows.length === 1 && (qualified || !ambiguousMembers.get(sf)?.has(name))) return rows[0].id;
      const start = lineOf(sf, decl.getStart(sf));
      const end = lineOf(sf, (decl.name || decl).getStart(sf));
      return unique(rows.filter(row => row.line >= start && row.line <= end));
    }
    if (ts.isConstructorDeclaration(decl)) return graphId(decl.parent);
  }

  function symbol(expr) {
    const sym = checker.getSymbolAtLocation(expr);
    return sym && sym.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(sym) : sym;
  }

  // Только явные implements/extends, по идентичности символа, а не имени метода.
  const implementations = new Map();
  for (const sf of program.getSourceFiles()) {
    if (sf.isDeclarationFile) continue;
    const members = new Set();
    const duplicates = new Set();
    ambiguousMembers.set(sf, duplicates);
    for (const cls of sf.statements) {
      if (!ts.isClassDeclaration(cls)) continue;
      for (const member of cls.members) {
        const name = ts.isConstructorDeclaration(member) ? 'constructor' : textName(member);
        if (members.has(name)) duplicates.add(name);
        members.add(name);
      }
      for (const clause of cls.heritageClauses || []) {
        for (const base of clause.types) {
          const sym = symbol(base.expression);
          if (!sym) continue;
          if (!implementations.has(sym)) implementations.set(sym, []);
          implementations.get(sym).push(cls);
        }
      }
    }
  }

  const edges = new Map();
  function add(from, to, inferred = false) {
    if (!from || !to || from === to) return;
    if (!edges.has(from)) edges.set(from, new Map());
    const targets = edges.get(from);
    if (!inferred || !targets.has(to)) targets.set(to, inferred ? 'calls_inferred' : 'calls_ts');
  }

  function directTarget(decl) {
    if (!decl) return;
    if (ts.isFunctionLike(decl) && decl.body) return graphId(binding(decl));
    if (ts.isClassDeclaration(decl)) return graphId(decl);
    const init = decl.initializer;
    if (init && (ts.isArrowFunction(init) || ts.isFunctionExpression(init) ||
        (ts.isCallExpression(init) && callbackWrappers.has(callName(init.expression))))) {
      return graphId(decl);
    }
  }

  // Для @Inject(TOKEN) тип параметра нередко any. Регистрации могут идти
  // после вызова, поэтому связываем их только по окончании обхода всех файлов.
  const providers = new Map();
  const injections = [];
  const tokenOf = expr => ts.isStringLiteral(expr) ? expr.text : symbol(expr);
  function recordProvider(obj) {
    const key = obj.properties.find(p => textName(p) === 'provide')?.initializer;
    if (!key) return;
    const value = obj.properties.find(p => textName(p) === 'useClass')?.initializer;
    const token = tokenOf(key);
    if (!token) return;
    const cls = value && symbol(value)?.valueDeclaration;
    // useFactory/useValue или вторая регистрация — конкретный класс неизвестен.
    providers.set(token, cls && ts.isClassDeclaration(cls) && !providers.has(token) ? cls : null);
  }

  function injection(expr) {
    if (!ts.isPropertyAccessExpression(expr) || !ts.isPropertyAccessExpression(expr.expression)) return;
    const field = symbol(expr.expression)?.valueDeclaration;
    if (!field || !ts.isParameter(field)) return;
    for (const dec of ts.getDecorators?.(field) || []) {
      const call = dec.expression;
      if (ts.isCallExpression(call) && callName(call.expression) === 'Inject' && call.arguments.length) {
        return tokenOf(call.arguments[0]);
      }
    }
  }

  function resolveCall(node, caller) {
    const expr = node.expression || node.tagName;
    const decl = checker.getResolvedSignature(node)?.declaration;
    // Сигнатура может указывать на перегрузку или тип переменной, а не реализацию.
    const target = directTarget(decl) || directTarget(symbol(expr)?.valueDeclaration);
    if (target) {
      add(caller, target);
    } else {
      const token = injection(expr);
      if (token) {
        injections.push([caller, token, textName(expr)]);
      } else if (decl && (ts.isMethodSignature(decl) || ts.isMethodDeclaration(decl))) {
        const base = decl.parent.name && symbol(decl.parent.name);
        const classes = implementations.get(base);
        if (classes?.length === 1) {
          const member = classes[0].members.find(m => textName(m) === textName(decl));
          add(caller, directTarget(member), true);
        }
      }
    }
    // Регистрация обработчика не гарантирует вызов. Не превращаем остальные
    // ссылки на функцию (тем более import) в рёбра вызовов.
    if (node.arguments && handlers.has(callName(expr))) {
      for (const arg of node.arguments) {
        if (ts.isIdentifier(arg) || ts.isPropertyAccessExpression(arg)) {
          add(caller, directTarget(symbol(arg)?.valueDeclaration), true);
        }
      }
    }
  }

  const strings = [];
  for (const sf of program.getSourceFiles()) {
    if (sf.isDeclarationFile) continue;
    const rel = sf.fileName.slice('/src/'.length);
    const fileId = unique(labels.get(sf.fileName).get(path.basename(rel)));
    function visit(node, caller) {
      if (ts.isFunctionLike(node) && node.body) {
        const bound = binding(node);
        const id = graphId(bound);
        if (bound !== node && ts.isCallExpression(node.parent)) add(caller, id, true);
        caller = id || caller;
      } else if (ts.isClassDeclaration(node)) {
        caller = graphId(node) || caller;
      } else if (ts.isObjectLiteralExpression(node)) {
        recordProvider(node);
      } else if (caller && (ts.isCallExpression(node) || ts.isNewExpression(node) ||
                 ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node))) {
        if (!node.tagName || !ts.isIdentifier(node.tagName) || !/^[a-z]/.test(node.tagName.text)) {
          resolveCall(node, caller);
        }
      } else if (ts.isStringLiteralLike(node) || ts.isTemplateExpression(node)) {
        if (node.end - node.pos >= 6 && !node.isUnterminated) {
          const text = literal(node, sf);
          if (text.length >= 4) strings.push([rel, caller, lineOf(sf, node.getStart(sf)), text]);
        }
      } else if (caller && ts.isJsxAttribute(node) && /^on[A-Z]/.test(textName(node))) {
        const expr = node.initializer?.expression;
        if (expr) add(caller, directTarget(symbol(expr)?.valueDeclaration), true);
      }
      ts.forEachChild(node, child => visit(child, caller));
    }
    visit(sf, fileId);
  }
  for (const [caller, token, name] of injections) {
    const cls = providers.get(token);
    if (cls) add(caller, directTarget(cls.members.find(m => textName(m) === name)), true);
  }
  const calls = [];
  for (const [from, targets] of edges) {
    for (const [to, relation] of targets) calls.push([from, to, relation]);
  }
  return { calls, strings, reused };
}

if (!process.argv[3]) {
  process.stdout.write(JSON.stringify(analyze(JSON.parse(fs.readFileSync(0, 'utf8')))));
} else {
  // Только унаследованный локальный сокет. Исходники и строки живут только в RAM.
  let idle;
  let active = 0;
  const expire = () => { idle = setTimeout(() => server.close(), 120000); };
  const server = require('node:net').createServer({ allowHalfOpen: true }, socket => {
    clearTimeout(idle);
    active++;
    socket.setTimeout(90000, () => socket.destroy());
    socket.on('error', () => socket.destroy());
    socket.on('close', () => { if (!--active) expire(); });
    let body = '';
    socket.setEncoding('utf8');
    socket.on('data', part => { body += part; });
    socket.on('end', () => {
      try {
        const input = JSON.parse(body);
        body = '';
        socket.end(JSON.stringify(analyze(input)));
      } catch {
        previous = undefined;
        socket.destroy(); // клиент сможет повторить запрос с чистым компилятором
      }
    });
  });
  server.listen({ fd: Number(process.argv[3]) }, expire);
}
