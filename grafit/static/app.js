'use strict';

const $ = selector => document.querySelector(selector);
const themeKey = 'grafit.theme';
const systemDark = window.matchMedia('(prefers-color-scheme: dark)');
const themePicker = $('.theme');

function applyTheme(value) {
  const mode = value === 'light' || value === 'dark' ? value : 'auto';
  themePicker.querySelector(`[value="${mode}"]`).checked = true;
  document.documentElement.dataset.theme = mode === 'auto' ? (systemDark.matches ? 'dark' : 'light') : mode;
}

let savedTheme;
try { savedTheme = localStorage.getItem(themeKey); } catch { /* Storage may be disabled. */ }
applyTheme(savedTheme);
themePicker.onchange = event => {
  const mode = event.target.value;
  applyTheme(mode);
  try { localStorage.setItem(themeKey, mode); } catch { /* Keep the selection for this page. */ }
};
systemDark.addEventListener('change', () => {
  if (themePicker.querySelector('[value="auto"]').checked) applyTheme('auto');
});
window.addEventListener('storage', event => {
  if (event.key === themeKey || event.key === null) applyTheme(event.newValue);
});

const project = $('#project');
const sections = Array.from(document.querySelectorAll('section'));
const result = id => $(`#${id} .result`);
const form = id => $(`#${id} form`);
const format = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 2});
const number = n => Number.isFinite(n) ? format.format(n) : '—';
const percent = n => Number.isFinite(n) ? `${number(n)} %` : 'Нет данных';
let active, statusData, pollTimer, statusRequest;

// API values only enter the document as text or option values, never as markup.
function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children);
  return node;
}
function svg(tag, attrs, text) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (text != null) node.textContent = text;
  return node;
}
function button(label, onClick, className = 'link') {
  const b = el('button', className, label);
  b.type = 'button';
  b.onclick = onClick;
  return b;
}
const row = (...nodes) => el('div', 'row', ...nodes);
const bar = (...nodes) => el('div', 'bar', ...nodes);
const card = (...nodes) => el('div', 'card', ...nodes);
const text = value => el('p', '', value);
const title = value => el('h2', '', value);
const badge = (label, tone = '') => el('span', `badge ${tone}`, label);
const note = (message, tone = '') => el('div', `note ${tone}`, message);
const loading = () => note('Получаем данные…', 'loading');
const path = (file, line) => el('div', 'path', line ? `${file}:${line}` : file);
const details = (label, ...nodes) => el('details', '', el('summary', '', label), ...nodes);
function meter(value, label) {
  const p = el('progress');
  p.setAttribute('aria-label', label);
  p.max = 100;
  if (Number.isFinite(value)) p.value = value;
  return p;
}
function metric(label, value, ratio, hint) {
  const item = el('div', 'card metric', el('small', '', label), el('strong', '', value ?? '—'));
  if (Number.isFinite(ratio)) item.append(meter(ratio, label));
  if (hint) item.append(text(hint));
  return item;
}

async function api(route, data, signal) {
  const request = {signal, mode: 'same-origin', cache: 'no-store', headers: {'X-Grafit': '1'}};
  if (data) {
    request.method = 'POST';
    request.headers['Content-Type'] = 'application/json';
    request.body = JSON.stringify(data);
  }
  const response = await fetch(`/api/v1/${route}`, request);
  const body = await response.json().catch(() => null);
  if (!response.ok || !body || body.error) {
    const error = new Error(body?.error || `Сервер не вернул данные (HTTP ${response.status})`);
    error.alternatives = body?.alternatives;
    throw error;
  }
  return body;
}

// Workspace and live monitoring. Only one poll is in flight, including after a pause or a model change.
function updateOptions(select, choices, preferred, empty) {
  if (choices.length === select.options.length && choices.every((name, i) => select.options[i].value === name)) return;
  const current = select.value;
  select.replaceChildren(...choices.map(name => new Option(name, name)));
  if (choices.includes(current)) select.value = current;
  else if (choices.includes(preferred)) select.value = preferred;
  if (!choices.length) select.add(new Option(empty, ''));
  select.disabled = !choices.length;
}
function setStatus(data) {
  const previous = project.value;
  statusData = data;
  $('#workspace').textContent = data.workspace || 'Grafit';
  updateOptions(project, data.projects.map(p => p.name), null, 'Нет проектов');
  const model = form('model').elements.model;
  const priorModel = model.value;
  updateOptions(model, data.models, data.chosen_model || data.model, 'Нет доступных моделей');
  if (model.value !== priorModel) clearReport('model');
  form('model').querySelector('button').disabled = !model.value || model.disabled;
  if (project.value !== previous) changeProject();
  if (active === 'map' && graph && project.value === previous) updateProjectStats();
  if (active === 'model') {
    $('#models').replaceChildren(metric('Модель индекса', data.model || 'Не задана'),
      metric('Следующая индексация', data.chosen_model || data.model || 'Не задана'));
  }
  if (active === 'indexing') renderIndexing(data);
  if (active === 'resources') renderResources(data.resources);
}
async function refreshStatus() {
  clearTimeout(pollTimer);
  statusRequest?.abort();
  const controller = statusRequest = new AbortController();
  const connection = $('#connection');
  try {
    const data = await api('status', null, controller.signal);
    if (controller.signal.aborted) return;
    setStatus(data);
    connection.textContent = 'На связи';
    connection.className = 'online';
    connection.title = `Обновлено в ${new Date().toLocaleTimeString('ru-RU')}`;
    $('#status-error').hidden = true;
  } catch (error) {
    if (controller.signal.aborted) return;
    connection.className = 'offline';
    connection.textContent = 'Нет связи';
    $('#status-error').textContent = `Не удалось обновить состояние. ${error.message}`;
    $('#status-error').hidden = false;
    $('#pause').disabled = true;
  } finally {
    if (!controller.signal.aborted && !document.hidden) {
      const live = active === 'indexing' || active === 'resources';
      pollTimer = setTimeout(refreshStatus, live ? 3000 : 30000);
    }
  }
}
function renderResources(resources) {
  const {cpu, ram_percent, ram_total_mb, ram_used_mb, gpu} = resources;
  const memory = (used, total) => `${number(used)} из ${number(total)} МБ`;
  const metrics = el('div', 'metrics', metric('Процессор · CPU', percent(cpu), cpu),
    metric('Оперативная память · RAM', percent(ram_percent), ram_percent, memory(ram_used_mb, ram_total_mb)));
  for (const device of gpu) {
    metrics.append(metric(`GPU · ${device.name}`, percent(device.utilization), device.utilization,
      `Видеопамять: ${memory(device.used_mb, device.total_mb)}`));
  }
  result('resources').replaceChildren(metrics);
  if (!gpu.length) result('resources').append(note('Данные о графическом процессоре недоступны.'));
}
const jobStates = new Map(Object.entries({
  preparing: 'Подготовка', queued: 'В очереди', running: 'В работе', paused: 'Пауза',
  completed: 'Готово', skipped: 'Пропущено', interrupted: 'Прервано', failed: 'Ошибка',
  embedding: 'Векторизация', indexing: 'Индексация', loading: 'Загрузка', uploading: 'Выгрузка',
  nodes: 'Узлы', edges: 'Связи', embeddings: 'Векторы', extracting: 'Извлечение'
}));
let pausing = false;
function renderIndexing(data) {
  $('#pause').textContent = data.paused ? 'Возобновить индексацию' : 'Приостановить индексацию';
  $('#pause').disabled = pausing;
  const jobs = $('#jobs');
  jobs.replaceChildren();
  if (data.paused) jobs.append(note('Установлена пауза. Выполняющиеся задачи остановятся на ближайшей контрольной точке.', 'warn'));
  if (!data.indexing.length) jobs.append(note('Задач индексации пока нет.'));
  for (const job of data.indexing) {
    const ratio = job.percent ?? (job.total ? job.done * 100 / job.total : null);
    const tone = ['failed', 'interrupted'].includes(job.state) ? 'bad' : job.state === 'completed' ? 'good' : '';
    const item = card(bar(title(job.project), badge(jobStates.get(job.state) || job.state, tone)));
    if (job.total || ratio) item.append(meter(ratio, job.project));
    const stats = row(`${number(job.done)} / ${job.total ? number(job.total) : '—'}`);
    if (Number.isFinite(ratio)) stats.append(badge(percent(ratio)));
    if (job.speed > 0) stats.append(el('small', '', `${number(job.speed)} ед./с`));
    if (job.eta > 0) stats.append(el('small', '', `Осталось ${number(Math.ceil(job.eta))} с`));
    item.append(stats);
    jobs.append(item);
  }
}
$('#pause').onclick = async () => {
  const target = result('indexing');
  pausing = $('#pause').disabled = true;
  target.replaceChildren(loading());
  try {
    await api('pause', {paused: !statusData.paused});
    target.replaceChildren();
  } catch (error) {
    target.replaceChildren(note(error.message, 'error'));
  } finally {
    pausing = false;
    refreshStatus();
  }
};

// Map: keep the layout stable on selection. Parallel contracts share a single directed line.
const network = $('#network');
const mapPanel = $('.map-layout');
let graph, mapRequest;
const view = {x: 0, y: 0, width: 0, height: 0, scale: 1};
function positionMap() {
  network.setAttribute('viewBox', `${view.x - view.width / 2} ${view.y - view.height / 2} ${view.width} ${view.height}`);
}
function zoom(factor, x = 0, y = 0) {
  const next = Math.max(0.6, Math.min(12, view.scale * factor));
  const ratio = view.scale / next;
  view.x += x * view.width * (1 - ratio);
  view.y += y * view.height * (1 - ratio);
  view.width *= ratio;
  view.height *= ratio;
  view.scale = next;
  positionMap();
}
function fitMap() {
  if (!graph || !network.clientWidth || !network.clientHeight) return;
  const {x, y, width, height} = $('#nodes').getBBox();
  const scale = Math.max((width + 60) / network.clientWidth, (height + 60) / network.clientHeight, 0.8);
  Object.assign(view, {x: x + width / 2, y: y + height / 2,
    width: network.clientWidth * scale, height: network.clientHeight * scale, scale: 1});
  positionMap();
}
new ResizeObserver(fitMap).observe(network);
$('#fit').onclick = fitMap;
$('#in').onclick = () => zoom(1.3);
$('#out').onclick = () => zoom(1 / 1.3);
network.addEventListener('wheel', event => {
  if (!(event.ctrlKey || event.metaKey)) return;
  event.preventDefault();
  const rect = network.getBoundingClientRect();
  zoom(event.deltaY < 0 ? 1.15 : 1 / 1.15, (event.clientX - rect.left) / rect.width - .5,
    (event.clientY - rect.top) / rect.height - .5);
}, {passive: false});
const pointers = new Map();
let dragged = false;
network.onpointerdown = event => {
  if (event.button !== 0) return;
  event.target.setPointerCapture(event.pointerId);
  dragged = pointers.size > 0;
  pointers.set(event.pointerId, event);
};
network.onpointermove = event => {
  const last = pointers.get(event.pointerId);
  if (!last) return;
  const dx = event.clientX - last.clientX, dy = event.clientY - last.clientY;
  if (!dragged && Math.hypot(dx, dy) < 4) return;
  dragged = true;
  pointers.set(event.pointerId, event);
  if (pointers.size === 1) {
    view.x -= dx * view.width / network.clientWidth;
    view.y -= dy * view.height / network.clientHeight;
    positionMap();
  } else if (pointers.size === 2) {
    const other = Array.from(pointers.values()).find(p => p !== event);
    const distance = p => Math.hypot(p.clientX - other.clientX, p.clientY - other.clientY);
    if (distance(last)) zoom(distance(event) / distance(last));
  }
};
network.onlostpointercapture = event => pointers.delete(event.pointerId);

function drawMap(data) {
  const points = new Map(data.nodes.map(({name}) => [name, {name, incoming: [], outgoing: []}]));
  const links = new Map();
  for (const edge of data.edges) {
    const source = points.get(edge.source), target = points.get(edge.target);
    if (!source || !target || source === target) continue;
    const pair = JSON.stringify([source.name, target.name]);
    let link = links.get(pair);
    if (!link) {
      link = {source, target, labels: []};
      links.set(pair, link);
      source.outgoing.push(link);
      target.incoming.push(link);
    }
    link.labels.push(edge.label === 'db' ? `БД · таблиц: ${edge.count}` : `${edge.label} × ${edge.count ?? 1}`);
  }
  graph = {points, links};
  const degree = p => p.incoming.length + p.outgoing.length;
  const ordered = Array.from(points.values()).sort((a, b) => degree(b) - degree(a));
  const nodes = $('#nodes');
  nodes.replaceChildren();
  // Concentric ellipses leave room for the horizontal labels even near the poles.
  let ring = 0, first = 0, size = 1;
  ordered.forEach((p, i) => {
    if (i === first + size) {
      ring++;
      first = i;
      size = Math.min(8 * ring, ordered.length - i);
    }
    const angle = (i - first) * 2 * Math.PI / size - (size > 2 ? Math.PI / 2 : 0);
    p.x = Math.round(280 * ring * Math.cos(angle));
    p.y = Math.round(166 * ring * Math.sin(angle));
    const node = p.node = svg('g', {transform: `translate(${p.x} ${p.y})`, tabindex: 0, role: 'button', 'aria-label': p.name});
    node.append(svg('title', {}, p.name), svg('rect', {x: -96, y: -31, width: 192, height: 62, rx: 13}),
      svg('circle', {cx: -67, cy: 0, r: 17}),
      svg('text', {x: -67, y: 6, class: 'letter', 'text-anchor': 'middle'}, p.name.slice(0, 1).toUpperCase()),
      svg('text', {x: -41, y: -3}, p.name.length > 15 ? `${p.name.slice(0, 14)}…` : p.name),
      svg('text', {x: -41, y: 16, class: 'sub'}, `Исх. ${p.outgoing.length}  ·  Вх. ${p.incoming.length}`));
    node.onclick = event => { if (!dragged || !event.detail) selectProject(p.name); };
    node.onkeydown = event => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        selectProject(p.name);
      }
    };
    nodes.append(node);
  });
  $('#totals').replaceChildren(el('strong', '', `Проектов: ${points.size}`), el('span', '', `Связей: ${links.size}`));
  for (const link of links.values()) {
    const {source: a, target: b} = link;
    const dx = b.x - a.x, dy = b.y - a.y;
    const length = Math.hypot(dx, dy);
    const bend = links.has(JSON.stringify([b.name, a.name])) ? 38 : 14;
    const x = (a.x + b.x) / 2 - dy * bend / length;
    const y = (a.y + b.y) / 2 + dx * bend / length;
    const anchor = p => {
      const ratio = Math.min(98 / Math.abs(x - p.x), 33 / Math.abs(y - p.y));
      return `${p.x + ratio * (x - p.x)} ${p.y + ratio * (y - p.y)}`;
    };
    link.line = svg('path', {d: `M${anchor(a)} Q${x} ${y} ${anchor(b)}`});
    link.line.append(svg('title', {}, `${a.name} → ${b.name}: ${link.labels.join(', ')}`));
  }
  mapPanel.hidden = false;
  highlightMap();
  fitMap();
}
function highlightMap() {
  if (!graph) return;
  const chosen = graph.points.get(project.value);
  const lines = $('#links');
  lines.replaceChildren();
  for (const {source, target, line} of graph.links.values()) {
    const kind = source === chosen ? 'outgoing' : target === chosen ? 'incoming' : 'other';
    line.setAttribute('class', kind);
    line.setAttribute('marker-end', `url(#arrow-${kind})`);
    if (kind === 'other') lines.prepend(line);
    else lines.append(line);
  }
  for (const point of graph.points.values()) point.node.setAttribute('aria-pressed', point === chosen);
  const inspector = $('#inspector');
  inspector.replaceChildren(el('span', 'eyebrow', 'Выбранный проект'), title(project.value || 'Выберите проект'),
    bar(button('Поиск по коду', () => { location.hash = 'search'; }),
      button('Качество графа', () => { location.hash = 'health'; })));
  inspector.append(el('div', 'row', el('small', 'project-stats')));
  updateProjectStats();
  if (!chosen) {
    inspector.append(text('Проект отсутствует на карте. Обновите данные.'));
    return;
  }
  for (const [key, label, peer] of [['outgoing', 'Зависит от', 'target'], ['incoming', 'Потребители', 'source']]) {
    const edges = chosen[key];
    inspector.append(el('h3', '', `${label} · ${edges.length}`));
    if (!edges.length) inspector.append(text('Нет подтверждений в коде'));
    for (const edge of edges) {
      const name = edge[peer].name;
      inspector.append(el('div', 'relation', button(name, () => selectProject(name)),
        ...edge.labels.map(label => badge(label, key === 'incoming' ? 'good' : ''))));
    }
  }
  inspector.scrollTop = 0;
}
function updateProjectStats() {
  const info = statusData?.projects.find(p => p.name === project.value);
  const stats = $('#inspector .project-stats');
  if (stats && info?.nodes != null) {
    stats.textContent = `Узлов: ${number(info.nodes)} · Связей: ${number(info.edges)}${info.short ? ` · ${info.short}` : ''}`;
  }
}
async function loadMap() {
  mapRequest?.abort();
  const controller = mapRequest = new AbortController();
  mapPanel.hidden = true;
  result('map').replaceChildren(loading());
  try {
    const data = await api('map', null, controller.signal);
    if (controller.signal.aborted) return;
    result('map').replaceChildren();
    if (data.nodes.length) drawMap(data);
    else result('map').append(note('В рабочей области нет проектов для отображения.'));
  } catch (error) {
    if (!controller.signal.aborted) result('map').replaceChildren(note(error.message, 'error'));
  }
}

// Search and static analysis.
function traceFrom(symbol, name) {
  if (name && name !== project.value) {
    selectProject(name);
    if (name !== project.value) return;
  }
  form('flow').elements.source.value = symbol;
  location.hash = 'flow';
  form('flow').requestSubmit();
}
function renderSearch(target, data) {
  for (const [name, source] of Object.entries(data.sources || {})) {
    if (source.verdict) target.append(row(badge(name), text(source.verdict)));
    if (source.freshness) target.append(el('small', '', source.freshness));
    if (source.message) target.append(note(source.message));
  }
  if (!data.items.length) target.append(note('Совпадений не найдено. Попробуйте другое описание.'));
  for (const hit of data.items) {
    const heading = row(title(hit.label));
    if (Number.isFinite(hit.score)) heading.append(badge(`Сходство ${number(hit.score)}`));
    if (hit.changed) heading.append(badge('Изменён после индексации', 'bad'));
    const item = card(bar(heading, button('Поток данных', () => traceFrom(`@id:${hit.node_id}`, hit.project))),
      row(badge(hit.project, 'good'), path(hit.file, hit.location)));
    if (hit.snippet) item.append(el('pre', '', el('code', '', hit.snippet)));
    else item.append(text('Фрагмент исходного кода недоступен.'));
    target.append(item);
  }
}
function renderFlow(target, data) {
  const source = data.source;
  const tree = card(title(source.label || source), path(source.sf || source.file || data.project, source.line || source.loc));
  const branches = new Map();
  const key = (name, id) => JSON.stringify([name, id]);
  const root = el('ul', 'tree');
  branches.set(key(data.project, source.id), root);
  tree.append(root);
  for (const step of data.steps) {
    const parent = branches.get(key(step.parent?.project, step.parent?.id)) || root;
    const direction = data.reverse ? '←' : '→';
    const summary = el('summary', '', badge(`${direction} ${step.relation}`), step.label);
    const info = el('details', '', summary, path(step.file, step.line));
    info.open = true;
    const confidence = step.confidence === 'inferred' ? 'Гипотеза' : step.confidence === 'compiler' ? 'Компилятор' : 'Структурная связь';
    info.append(row(badge(confidence, step.confidence === 'inferred' ? '' : 'good'), step.project));
    if (step.contract?.contract) info.append(text(step.contract.contract));
    const entry = el('li', '', info);
    if (step.id != null) {
      const list = el('ul', 'tree');
      branches.set(key(step.project, step.id), list);
      entry.append(list);
    }
    parent.append(entry);
  }
  target.append(tree);
  if (!data.steps.length) target.append(note('В этом направлении связи не найдены.'));
  if (data.truncated || data.partial) target.append(note('Показана часть маршрутов. Уточните исходный символ.', 'warn'));
  if (data.scope) target.append(text(data.scope));
}
function renderDuplicates(target, data) {
  if (!data.items.length) return target.append(note('По заданным условиям дубликатов не найдено.'));
  target.append(title(`Групп совпадений: ${number(data.total)}`));
  for (const group of data.items) {
    const list = el('div', 'list');
    for (const [id, label, file, location] of group.members) {
      list.append(el('div', '', bar(el('strong', '', label), button('Поток данных', () => traceFrom(`@id:${id}`))), path(file, location)));
    }
    const item = card(bar(row(badge(group.literal ? 'Копипаст' : 'Похожая логика'), `Участников: ${group.size}`),
      el('small', '', `Дистанция: ${group.min_dist.toFixed(4)}–${group.max_dist.toFixed(4)}`)), list);
    if (group.contract) item.append(text('Возможны разные реализации одного контракта.'));
    target.append(item);
  }
}
function renderReview(target, data) {
  if (!data.total) return target.append(note('Между версиями нет видимых изменений.'));
  target.append(el('div', 'metrics', metric('Изменено файлов', data.total), metric('Файлов кода', data.code_files),
    metric('Связанных тестов на странице', data.tests_total)));
  if (data.scope) target.append(text(data.scope));
  const files = new Map(data.files.map(file => [file.sf, file]));
  const states = new Map([['A', 'Добавлен'], ['D', 'Удалён'], ['M', 'Изменён'], ['R', 'Переименован']]);
  const changes = new Map([['deleted', 'Удалён'], ['added', 'Добавлен'], ['modified', 'Изменён'], ['possible', 'Возможно изменён']]);
  const list = el('div', 'list');
  for (const name of data.changed_files) {
    const file = files.get(name);
    const heading = row(path(name));
    if (file) heading.prepend(badge(states.get(file.status) || file.status));
    const line = el('div', '', heading);
    if (file?.warning) line.append(text(file.warning));
    if (file?.symbols.length) {
      const symbols = details(`Символы: ${file.symbols_total ?? file.symbols.length}`);
      for (const s of file.symbols) {
        const entry = row(badge(changes.get(s.change) || s.change), s.label);
        if (s.signature_changed) entry.append(badge('Изменена сигнатура', 'bad'));
        if (s.old_line || s.new_line) entry.append(el('small', '', `${s.old_line ?? '—'} → ${s.new_line ?? '—'}`));
        symbols.append(entry);
      }
      line.append(symbols);
    }
    list.append(line);
  }
  target.append(card(title('Файлы'), list));
  if (data.tests?.length) target.append(card(details('Связанные тесты', ...data.tests.map(t => row(path(t.sf), badge(t.relation))))));
  if (data.signature_changes?.length) {
    target.append(card(title('Изменения сигнатур'), ...data.signature_changes.map(s =>
      details(`${s.label} · потребителей без изменений: ${s.consumers_total}`, path(s.sf), ...s.unchanged_consumers.map(f => path(f))))));
  }
  if (data.new_cycles?.length) target.append(note(`Новых циклов зависимостей: ${data.new_cycles.length}`, 'warn'));
  if (Object.entries(data.truncated || {}).some(([key, limited]) => key !== 'files' && limited)) {
    target.append(note('Некоторые результаты анализа ограничены по объёму.', 'warn'));
  }
}
function renderHealth(target, data) {
  const coverage = data.file_coverage;
  const ratio = coverage?.expected ? 100 * coverage.indexed / coverage.expected : null;
  const metrics = el('div', 'metrics', metric('Узлы', number(data.nodes)), metric('Связи', number(data.edges)),
    metric('Файлы кода', number(data.code_files)), metric('Покрытие файлов', percent(ratio), ratio,
      coverage && `${number(coverage.indexed)} из ${number(coverage.expected)}`));
  target.append(metrics, text(`Свежесть: ${data.freshness}`));
  for (const warning of data.warnings) target.append(note(warning, 'warn'));
  if (coverage?.missing_examples?.length) {
    target.append(card(details(`Файлы без узлов: ${coverage.missing}`, ...coverage.missing_examples.map(name => path(name)))));
  }
  if (coverage?.scope) target.append(text(coverage.scope));
  const categories = {code: 'Код', tests: 'Тесты', sql: 'SQL', config: 'Конфигурация', locale: 'Локализация', data_json: 'Прочие JSON'};
  for (const [label, groups] of [['По назначению', coverage?.by_type], ['По расширению', coverage?.by_extension]]) {
    if (!groups || !Object.keys(groups).length) continue;
    const rows = Object.entries(groups).map(([key, counts]) =>
      bar(categories[key] || key, `${number(counts.indexed)} из ${number(counts.expected)}`,
        meter(counts.percent, key), percent(counts.percent)));
    target.append(card(details(label, ...rows)));
  }
  const stats = el('div', 'list');
  for (const [key, value] of [['Узлы без вектора поиска', data.missing_embeddings], ['Изолированные узлы', data.isolated],
    ['Отсутствующие или повторные ID', data.duplicate_or_missing_ids], ['Код без файла', data.code_without_file],
    ['Код без номера строки', data.code_without_location], ['Структурные связи', data.structural_edges],
    ['Предполагаемые связи', data.inferred_edges], ['Тестовые файлы', data.test_files]]) {
    stats.append(bar(key, el('strong', '', number(value))));
  }
  target.append(card(title('Состав графа'), stats));
  const relations = el('div', 'list');
  for (const [name, count] of Object.entries(data.relations).sort((a, b) => b[1] - a[1])) {
    relations.append(bar(path(name), number(count), meter(100 * count / data.edges, name)));
  }
  if (relations.childElementCount) target.append(card(title('Типы связей'), relations));
}

function reportTable(headers, rows) {
  const head = el('tr', '', ...headers.map(label => el('th', '', label)));
  const body = el('tbody');
  for (const cells of rows) body.append(el('tr', '', ...cells.map(value => el('td', '', value))));
  return el('div', 'report-table', el('table', '', el('thead', '', head), body));
}
function qualityIndex(index) {
  const {availability, coverage, code_files, docs_files, stale, state} = index;
  const panel = card(bar(title('Состояние индекса'), button('Проверить граф', () => {
    location.hash = 'health';
    form('health').requestSubmit();
  })));
  if (availability !== 'loaded') {
    panel.append(note(availability === 'missing' ? 'Граф не загружен в базу.' :
      'Не удалось прочитать граф. Покрытие файлов недоступно.', 'warn'));
  } else {
    const known = state !== 'unknown' && (code_files !== null || state === 'fresh');
    const label = stale ? 'Нужно обновить' : known ? 'Индекс актуален' : 'Свежесть неизвестна';
    const summary = row(badge(label, stale ? 'bad' : known ? 'good' : ''));
    if (index.behind) {
      const drift = index.code_behind === null ? '' :
        ` (код: ${number(index.code_behind)}, документы: ${number(index.docs_behind)})`;
      summary.append(text(`Коммитов после сборки: ${number(index.behind)}${drift}`));
    }
    if (code_files || docs_files) summary.append(text(`Изменено файлов: код — ${number(code_files)}, документы — ${number(docs_files)}`));
    if (state === 'diverged') summary.append(text('История Git разошлась'));
    if (index.reason === 'missing_manifest') summary.append(text('Недоступен снимок файлов'));
    panel.append(summary);
    if (coverage?.expected) {
      panel.append(bar(el('strong', '', `Покрытие файлов · ${percent(coverage.percent)}`),
        `${number(coverage.indexed)} из ${number(coverage.expected)}`),
        meter(coverage.percent, 'Покрытие файлов'), el('small', '', coverage.scope));
    } else panel.append(text(coverage ? 'Нет файлов для оценки покрытия.' : 'Не удалось проверить покрытие файлов.'));
  }
  if (index.built_at) panel.append(text([
    `Последняя сборка: ${index.built_at.replace('T', ' ')}`, index.short, index.model,
    `Узлов: ${number(index.nodes)}`, `Связей: ${number(index.edges)}`
  ].filter(Boolean).join(' · ')));
  return panel;
}
function qualityRoles(roles) {
  const labels = new Map(Object.entries({
    configured: 'Настроен', missing: 'Не найден', denied: 'Запрещён', unsupported: 'Не поддерживается',
    allowed: 'Разрешён', partial: 'Частично', verified: 'Есть доступ', unverified: 'Нет проверки'
  }));
  const clients = new Map([['claude', 'Claude Code'], ['omp', 'OMP'], ['opencode', 'OpenCode']]);
  const panel = card(bar(title('Доступность MCP по ролям'), button('Настроить клиент', () => { location.hash = 'configure'; })),
    text('Настройки не подтверждают доступ в запущенном агенте. Данные сессии действуют один час.'));
  if (!roles.length) panel.append(note('В проекте не найдены роли для проверки.'));
  const groups = new Map();
  for (const item of roles) {
    if (!groups.has(item.client)) groups.set(item.client, []);
    groups.get(item.client).push(item);
  }
  for (const [client, entries] of groups) {
    const verified = entries.filter(item => item.runtime === 'verified').length;
    const rows = entries.map(({role, config, access, runtime, available, total}) => [
      path(role), labels.get(config) || config, labels.get(access) || access,
      badge(labels.get(runtime) || runtime, runtime === 'verified' ? 'good' : runtime === 'unverified' ? '' : 'bad'),
      runtime === 'unverified' ? '—' : `${number(available)} / ${number(total)}`
    ]);
    const group = details(`${clients.get(client) || client} · доступ подтверждён для ${verified} из ${entries.length} ролей`,
      reportTable(['Роль', 'Настройки', 'Права', 'Сессия', 'Подтверждено инструментов'], rows));
    group.open = !panel.querySelector('details');
    panel.append(group);
  }
  panel.append(details('Как проверить сессию', text('Передайте отчёт о доступных инструментах из проверяемой сессии. Пример для Claude Code:'),
    el('pre', '', 'grafit readiness --client claude --role dev --session ID --evidence session.json')));
  return panel;
}
function renderQuality(target, {metrics, index, roles}) {
  const {explicit, implicit, duplicates} = metrics.usefulness;
  const rated = (label, stats, positive) => metric(label, stats.rated ? percent(100 * stats.share) : 'Нет оценок',
    null, stats.rated ? `${number(positive)} из ${number(stats.rated)} оценок` : 'Только явные оценки');
  const timings = Object.entries(metrics.latency).sort(([, a], [, b]) => b.p95_ms - a.p95_ms);
  const worst = timings.find(([, stats]) => stats.samples);
  const ms = n => Number.isFinite(n) ? `${number(n)} мс` : '—';
  target.append(el('div', 'metrics',
    metric('Ошибки', number(metrics.errors), null, `Вызовов: ${number(metrics.calls)}`),
    metric('Максимальный p95', worst ? ms(worst[1].p95_ms) : 'Нет замеров', null, worst?.[0]),
    rated('Полезность поиска', explicit, explicit.useful),
    rated('Ложные дубли', duplicates, duplicates.false_positives)));
  target.append(el('small', '', `Вызовы проекта за последние ${number(metrics.window_bytes / 1048576)} МиБ журнала. Оценки — за всё время.`));
  if (!metrics.logging) target.append(note('Запись статистики отключена. Данные могут быть неполными.', 'warn'));
  else if (!metrics.calls) target.append(note('В локальном журнале нет вызовов для выбранного проекта.'));
  target.append(qualityIndex(index), qualityRoles(roles));
  const errors = [];
  for (const [tool, codes] of Object.entries(metrics.errors_by_tool)) {
    for (const [code, count] of Object.entries(codes)) {
      errors.push([path(tool), code, metrics.error_reasons[code], number(count)]);
    }
  }
  if (errors.length) target.append(card(title('Причины ошибок'), reportTable(['Инструмент', 'Код', 'Причина', 'Ошибок'], errors)));
  if (metrics.degraded) target.append(note(`Вызовов с ограниченным результатом: ${number(metrics.degraded)}`, 'warn'));
  if (timings.length) {
    const phases = new Map([['queue', 'Очередь'], ['embed', 'Эмбеддинг'], ['db', 'FalkorDB'], ['ranking', 'Ранжирование']]);
    const rows = timings.map(([tool, stats]) => {
      const parts = [];
      for (const [key, phase] of Object.entries(stats.phases || {})) {
        if (phase.samples) parts.push(text(`${phases.get(key) || key}: ${ms(phase.p95_ms)} (${number(phase.samples)})`));
      }
      return [parts.length ? details(tool, el('small', '', 'p95 по этапам (замеров)'), ...parts) : path(tool),
        number(stats.samples), ms(stats.p50_ms), ms(stats.p95_ms), ms(stats.max_ms)];
    });
    const panel = card(title('Задержки'), text('p95 — время, за которое завершились 95 % вызовов инструмента.'),
      reportTable(['Инструмент', 'Замеров', 'Медиана', 'p95', 'Максимум'], rows));
    for (const signal of metrics.degradation) {
      panel.append(note(`${signal.tool} · рост ${signal.metric.replace('_ms', '')}: ${ms(signal.previous)} → ${ms(signal.current)}`, 'warn'));
    }
    target.append(panel);
  }
  target.append(card(title('Использование результатов поиска'),
    row(text(`Подтверждено повторных использований: ${number(explicit.reused)}`), text(`Отклонено: ${number(explicit.rejected)}`)),
    text('Косвенные признаки ниже не заменяют явную оценку.'),
    row(text(`Поисков с метаданными: ${number(implicit.searches)}`), text(`Пустых: ${number(implicit.empty)}`),
      text(`Возможных переформулировок: ${number(implicit.possible_reformulations)}`),
      text(`Возможных повторных использований: ${number(implicit.reuse)}`))));
}

const feedbackForm = form('feedback');
const feedbackStates = new Map(Object.entries({
  new: 'Новое', confirmed: 'Подтверждено', unverified: 'Требует проверки', not_reproduced: 'Не воспроизведено',
  fixed: 'Исправлено', regression: 'Регрессия', closed: 'Закрыто'
}));
const feedbackCategories = new Map(Object.entries({
  false_positive: 'Ложное срабатывание', false_negative: 'Пропущенный результат', ranking: 'Ошибка ранжирования',
  wrong_dependency: 'Неверная зависимость', missing_dependency: 'Пропущенная зависимость', parse_error: 'Ошибка разбора',
  unsupported: 'Нет поддержки конструкции', stale_index: 'Устаревший индекс', slow: 'Медленная работа',
  verbose: 'Избыточный ответ', unclear: 'Непонятный ответ', feature: 'Недостающая возможность',
  error: 'Ошибка инструмента', success: 'Полезный результат', suggestion: 'Предложение'
}));
for (const [key, label] of feedbackStates) feedbackForm.elements.status.add(new Option(label, key));
for (const [key, label] of feedbackCategories) feedbackForm.elements.category.add(new Option(label, key));
feedbackForm.elements.project.onchange = () => feedbackForm.requestSubmit();
$('#feedback-reset').onclick = () => {
  feedbackForm.reset();
  feedbackForm.requestSubmit();
};

const feedbackDate = new Intl.DateTimeFormat('ru-RU', {dateStyle: 'short', timeStyle: 'short'});
const seenAt = ts => feedbackDate.format(new Date(ts));
const priorityLabels = new Map([['high', 'Высокий'], ['medium', 'Средний'], ['low', 'Низкий']]);
function feedbackStatus(status) {
  return badge(feedbackStates.get(status) || status, status === 'regression' ? 'bad' : status === 'fixed' ? 'good' : '');
}
function feedbackDetails(issue) {
  const info = el('div', 'feedback-info', text(`Проекты: ${issue.projects.join(', ')}`),
    text(`Агенты: ${issue.agents.join(', ') || '—'}`), text(`Затронутые версии: ${issue.versions.join(', ') || '—'}`),
    text(`Первое сообщение: ${seenAt(issue.first_seen)} · Последнее: ${seenAt(issue.last_seen)}`));
  if (issue.expected) info.append(text(`Ожидалось: ${issue.expected}`));
  if (issue.examples.length) {
    const examples = el('div', 'list');
    for (const entry of issue.examples) {
      const meta = [seenAt(entry.ts), entry.project, entry.agent, entry.version, entry.task].filter(Boolean);
      const example = el('div', '', row(el('small', '', meta.join(' · ')),
        badge(entry.verified ? 'Проверено агентом' : 'Наблюдение')), el('div', '', entry.description));
      if (entry.file) example.append(path(entry.file, entry.line));
      if (entry.expected && entry.expected !== issue.expected) example.append(text(`Ожидалось: ${entry.expected}`));
      if (entry.call_id) example.append(el('small', '', `Вызов: ${entry.call_id}`));
      examples.append(example);
    }
    info.append(el('h3', '', 'Примеры сообщений'), examples);
  }
  info.append(el('h3', '', 'История проверок'));
  if (!issue.history.length) info.append(text('Повторных проверок ещё не было.'));
  for (const event of issue.history) {
    const meta = [seenAt(event.ts), event.project, event.version].filter(Boolean);
    info.append(row(el('small', '', meta.join(' · ')), feedbackStatus(event.status), event.reason));
  }
  return info;
}
function feedbackIssue(issue) {
  const heading = el('summary', '', el('span', 'issue-description',
    el('small', '', `${issue.id} · ${issue.tool} · ${feedbackCategories.get(issue.category) || issue.category}`),
    el('strong', '', issue.description)),
    el('span', '', `Отчётов: ${number(issue.count)}`), el('span', '', `Проектов: ${number(issue.projects.length)}`),
    el('span', '', `Агентов: ${number(issue.agents.length)}`),
    badge(`Приоритет: ${priorityLabels.get(issue.priority) || issue.priority}`, issue.priority === 'high' ? 'bad' : ''),
    feedbackStatus(issue.status));
  const item = el('details', 'issue', heading);
  item.addEventListener('toggle', () => item.append(feedbackDetails(issue)), {once: true});
  return item;
}
const taskOutcomes = new Map(Object.entries({
  completed: 'Завершено', blocked: 'Заблокировано', partial: 'Частично выполнено', failed: 'Не выполнено',
  cancelled: 'Отменено', abandoned: 'Прервано'
}));
function taskFeedbackItem(task) {
  const meta = [seenAt(task.ts), task.project, task.agent, task.version].filter(Boolean);
  const item = el('div', '', bar(el('h3', '', task.task),
    row(badge(taskOutcomes.get(task.outcome) || task.outcome), badge(`Полезность: ${number(task.usefulness)} из 5`))),
    el('small', '', meta.join(' · ')));
  for (const [key, label] of [['helped_with', 'Чем помог Grafit'], ['problems', 'Проблемы'],
    ['workarounds', 'Как решили'], ['suggestions', 'Предложения']]) {
    if (task[key].length) item.append(el('strong', '', label), el('ul', '', ...task[key].map(value => el('li', '', value))));
  }
  return item;
}
function feedbackTasks({project, days, version, agent}) {
  const list = el('div', 'list task-feedback');
  const footer = row();
  const panel = details('Отзывы по задачам', list, footer);
  async function load(offset) {
    footer.replaceChildren(loading());
    try {
      const page = await api('feedback', {view: 'tasks', project, days, version, agent, offset, limit: 5});
      list.append(...page.items.map(taskFeedbackItem));
      footer.replaceChildren(text(`Показано: ${number(list.childElementCount)} из ${number(page.total)}`));
      if (page.next_offset != null) footer.append(button('Ещё отзывы', () => load(page.next_offset)));
    } catch (error) {
      footer.replaceChildren(note(error.message, 'error'), button('Повторить', () => load(offset)));
    }
  }
  panel.addEventListener('toggle', () => load(0), {once: true});
  return panel;
}
function renderFeedback(target, {summary, items, total, enabled, offset, signal_labels}, params) {
  if (!enabled) target.append(note('Сбор обратной связи отключён.', 'warn'));
  if (!offset) {
    for (const key of ['agent', 'version']) {
      const input = feedbackForm.elements[key];
      if (!input.value) input.list.replaceChildren(...Object.keys(summary[`by_${key}`]).sort().map(name => new Option(name, name)));
    }
  }
  target.append(el('div', 'metrics',
    metric('Сообщений агентов', number(summary.reports)), metric('Уникальных замечаний', number(summary.issues)),
    metric('Подтверждено', number(summary.confirmed)), metric('Исправлено', number(summary.fixed)),
    metric('Регрессий', number(summary.regressions))));
  const signals = Object.entries(summary.implicit);
  const average = summary.average_usefulness == null ? 'нет оценок' : `${number(summary.average_usefulness)} из 5`;
  const signalList = details(`Косвенные сигналы: ${number(signals.reduce((sum, [, count]) => sum + count, 0))}`,
    text('Это наблюдения, а не оценки пользователей или подтверждённые ошибки.'));
  for (const [signal, count] of signals) signalList.append(bar(signal_labels[signal], el('strong', '', number(count))));
  const overview = card(bar(title('Итоги задач'), text(`Оценок: ${number(summary.tasks)}`),
    text(`Средняя полезность: ${average}`)));
  if (params.status || params.category) overview.append(el('small', '', 'Категория и статус применяются только к замечаниям.'));
  if (summary.tasks) overview.append(feedbackTasks(params));
  overview.append(signalList);
  target.append(overview);
  if (!items.length) {
    target.append(note('Замечаний по выбранным фильтрам нет.'));
    return;
  }
  target.append(card(bar(title('Замечания'), text(`${number(offset + 1)}–${number(offset + items.length)} из ${number(total)}`)),
    el('div', 'issues', ...items.map(feedbackIssue))));
}

// A preview is valid only for the exact submitted choices. Input changes and project changes revoke it.
const reports = {search: renderSearch, flow: renderFlow, dupes: renderDuplicates, review: renderReview,
  health: renderHealth, quality: renderQuality, feedback: renderFeedback};
const requests = new Map();
function clearReport(id) {
  requests.get(id)?.abort();
  requests.delete(id);
  result(id).replaceChildren();
}
function preview(target, id, data, params) {
  const content = id === 'configure' ? data.preview : data.message;
  const item = card(title(id === 'configure' ? `Изменения в проекте ${params.project}` : params.model));
  if (data.blocked) {
    const tasks = data.active_tasks?.length ? ` Активные задачи: ${data.active_tasks.join(', ')}.` : '';
    item.append(note((data.deferred ? 'Изменения отложены.' : 'Применение заблокировано. Повторите предпросмотр позже.') + tasks, 'warn'));
  }
  if (content) item.append(id === 'configure' ? el('pre', '', content) : text(content));
  if (!data.blocked) {
    if (data.changed === false || !content) item.append(text('Нет изменений для применения.'));
    else item.append(el('small', '', 'Предпросмотр действителен 5 минут.'),
      button('Применить', () => submit(id, {...params, apply: true}), 'primary'));
  }
  target.append(item);
}
async function submit(id, params) {
  const target = result(id);
  if (requests.get(id)?.applying) return;
  clearReport(id);
  if (id !== 'model' && id !== 'feedback' && !params.project) return target.append(note('Сначала выберите проект.', 'warn'));
  const controller = new AbortController();
  controller.applying = params.apply;
  requests.set(id, controller);
  target.append(loading());
  if (params.apply) {
    for (const control of form(id).elements) control.disabled = true;
    if (id === 'configure') project.disabled = true;
  }
  try {
    const data = await api(id, params, controller.signal);
    if (controller.signal.aborted) return;
    target.replaceChildren();
    if (params.apply === false || data.blocked) preview(target, id, data, params);
    else if (params.apply) {
      const message = id === 'model' ? `Выбор сохранён. ${data.message}` :
        (data.changed ? `Записано: ${data.files.join(', ')}` : 'Файлы не изменены.');
      target.append(note(message, 'success'));
      for (const conflict of data.conflicts || []) target.append(note(conflict, 'warn'));
      refreshStatus();
    } else {
      reports[id](target, data, params);
      if (data.next_offset != null || data.offset > 0) {
        const pager = row();
        const go = offset => {
          submit(id, {...params, offset});
          form(id).scrollIntoView({block: 'start'});
        };
        if (data.offset > 0) pager.append(button('Назад', () => go(Math.max(0, data.offset - (params.k || data.limit || 20))), ''));
        pager.append(text(`С позиции ${data.offset + 1}`));
        if (data.next_offset != null) pager.append(button('Далее', () => go(data.next_offset), ''));
        target.append(pager);
      }
    }
  } catch (error) {
    if (controller.signal.aborted) return;
    target.replaceChildren(note(error.message, 'error'));
    if (id === 'flow') for (const alt of error.alternatives || []) {
      target.append(button(`${alt.label} · ${alt.sf}`, () => traceFrom(`@id:${alt.id}`)));
    }
  } finally {
    if (params.apply) {
      for (const control of form(id).elements) control.disabled = false;
      if (id === 'configure') {
        project.disabled = !project.value;
        form(id).elements.placement.disabled = !form(id).elements.instructions.checked;
      }
    }
    if (requests.get(id) === controller) requests.delete(id);
  }
}
for (const current of document.forms) {
  const id = current.closest('section').id;
  current.oninput = () => {
    clearReport(id);
    if (id === 'configure') current.elements.placement.disabled = !current.elements.instructions.checked;
  };
  current.onsubmit = event => {
    event.preventDefault();
    const body = new FormData(current);
    const fields = Object.fromEntries(body);
    for (const name of Object.keys(fields)) fields[name] = fields[name].trim();
    if (id === 'feedback') return submit(id, {...fields, days: Number(fields.days)});
    if (Object.values(fields).includes('')) {
      result(id).replaceChildren(note('Заполните все поля.', 'warn'));
      return;
    }
    if (id !== 'model') fields.project = project.value;
    if (fields.projects) {
      fields.projects = body.getAll('projects');
      if (fields.projects.length > 7) {
        result(id).replaceChildren(note('Выберите не более семи дополнительных проектов.', 'warn'));
        return;
      }
    }
    if (id === 'flow') fields.reverse = fields.reverse === 'true';
    if (id === 'dupes') fields.threshold = Number(fields.threshold);
    if (id === 'search') fields.k = 8;
    if (['dupes', 'search', 'review'].includes(id)) fields.offset = 0;
    if (id === 'configure') {
      fields.instructions = current.elements.instructions.checked;
      if (fields.instructions && fields.placement !== 'keep') fields.include = fields.placement === 'include';
      delete fields.placement;
    }
    if (id === 'configure' || id === 'model') fields.apply = false;
    submit(id, fields);
  };
}
function changeProject() {
  for (const id of [...Object.keys(reports), 'configure']) clearReport(id);
  for (const scope of document.querySelectorAll('.scope')) {
    scope.hidden = statusData.projects.length < 2;
    const choices = scope.querySelector('.row');
    choices.replaceChildren();
    for (const {name} of statusData.projects) {
      if (name === project.value) continue;
      const box = el('input');
      box.type = 'checkbox';
      box.name = 'projects';
      box.value = name;
      choices.append(el('label', '', box, name));
    }
  }
  highlightMap();
  refreshDashboard();
}
function refreshDashboard() {
  if (!statusData) return;
  if (active === 'quality') submit(active, {project: project.value});
  if (active === 'feedback') {
    const select = feedbackForm.elements.project;
    if (select.options.length === 1) {
      for (const {name} of statusData.projects) select.add(new Option(name, name));
    }
    feedbackForm.requestSubmit();
  }
}
function selectProject(name) {
  if (project.disabled || name === project.value || !statusData?.projects.some(p => p.name === name)) return;
  project.value = name;
  changeProject();
}
project.onchange = changeProject;
const links = document.querySelectorAll('nav a');
for (const link of links) {
  const icon = svg('svg', {class: 'icon', viewBox: '0 0 24 24', 'aria-hidden': 'true'});
  icon.append(svg('use', {href: `#i-${link.hash.slice(1)}`}));
  link.prepend(icon);
}
for (const icon of document.querySelectorAll('svg.icon')) icon.setAttribute('viewBox', '0 0 24 24');
function navigate() {
  active = sections.find(s => `#${s.id}` === location.hash)?.id || 'map';
  project.parentElement.hidden = active === 'feedback';
  $('#feedback-scope').hidden = active !== 'feedback';
  for (const section of sections) section.hidden = section.id !== active;
  for (const link of links) {
    if (link.hash === `#${active}`) {
      link.setAttribute('aria-current', 'page');
      link.scrollIntoView({block: 'nearest', inline: 'nearest'});
    } else link.removeAttribute('aria-current');
  }
  document.title = `${$(`#${active} h1`).textContent} · Grafit`;
  window.scrollTo(0, 0);
  if (active === 'map' && !graph) loadMap();
  refreshDashboard();
  const live = active === 'indexing' || active === 'resources';
  if (live || active === 'model') {
    if (statusData) setStatus(statusData);
    else if (active === 'resources') result('resources').replaceChildren(loading());
    else if (active === 'indexing') $('#jobs').replaceChildren(loading());
  }
  if (!statusData || live || active === 'model') refreshStatus();
}
$('#refresh').onclick = () => {
  refreshStatus();
  if (active === 'map') loadMap();
  refreshDashboard();
};
window.addEventListener('hashchange', navigate);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(pollTimer);
  else refreshStatus();
});
navigate();
