# grafit

**Code knowledge-graph + семантический поиск по коду, доступный из любого чата через MCP.**

grafit строит граф знаний кодовой базы (через [graphify](https://github.com/safishamsi/graphify)),
заливает его в **FalkorDB** с **локальными эмбеддингами** (fastembed, без API) и даёт
гибридный поиск: вектор + граф-обход + фильтры. Один инстанс FalkorDB, **один именованный
граф на проект**. MCP-сервер делает поиск доступным в Claude Code, Cursor и любом
MCP-клиенте.

## Возможности
- Семантический поиск по коду (мультиязычный: русский запрос → англоязычный код).
- Эмбеддинг = имя символа + **сниппет исходника** → находит по смыслу, а не по имени.
- Граф-обход: от найденного узла к связанным (тест → реализация, вызовы, импорты).
- При небольших изменениях обновляются сами узлы и рёбра FalkorDB, а не весь граф.
- Гибридный поиск, фильтр служебного кода, объяснение ранжирования и опциональный кросс-энкодер.
- **Общий сервис эмбеддингов** (`grafit-embed`): модель грузится в RAM один раз и отвечает
  всем агентам/процессам по HTTP — нет N×копий модели в памяти.
- Eval-харнесс (recall@k, MRR) для измеримой настройки.
- Собственная веб-панель `grafit ui`, HTTP API и SSE для внешних оркестраторов.
- Локальный запуск FalkorDB (SSPL self-host), эмбеддинги на CPU или GPU.

## Установка
```bash
uv tool install grafit-mcp           # или: pipx install grafit-mcp
uv tool install graphifyy            # экстрактор графа (нужен для `grafit load`)
```
Требуется Python 3.10–3.13. Для установки из этой рабочей копии вместо пакета из
реестра используйте `uv tool install .` в корне Grafit. На новом компьютере:

```bash
grafit hardware
cd /path/to/your/project
grafit setup                         # мастер, подтверждение перед записью
grafit doctor --json
```

Для автоматизации: `grafit init . --client claude --client omp --backend docker`
покажет план; добавьте `--apply` для подключения, запуска служб и индексации.
`grafit setup --client opencode --client codex` без выбора backend использует существующие
службы. `--no-index` и `--no-instructions` отключают отдельные шаги.
`grafit instructions .` показывает обновление управляемых блоков под стек проекта,
`--apply` применяет план. Изменённый вручную блок требует ручного слияния.
Настройка не подтверждает доверие проекту в клиенте за пользователя.

**Без Docker.** Для Linux x86-64/arm64 и macOS Apple Silicon используйте Python 3.12–3.13,
`uv tool install 'grafit-mcp[native]'` (из checkout — `uv tool install '.[native]'`).
Затем `grafit native install`, `grafit native start`, `grafit init . --client claude --apply`.
Вместо поставляемых двоичных файлов можно указать `GRAFIT_REDIS_SERVER` и
`GRAFIT_FALKOR_MODULE`. `grafit native status` и `grafit native stop` — управление процессами.
Не запускайте нативный и контейнерный серверы на одних портах.

**Без сети.** Заранее установите пакеты, graphify и нужные компиляторы, загрузите образы
при использовании Docker. Выполните `grafit offline prepare` (можно `--no-rerank`),
затем `grafit offline enable` — повторная проверка моделей из локального кэша.
`grafit offline status` / `grafit offline disable` управляют режимом. `GRAFIT_OFFLINE=1`
принудительно включает его. Это ограничение Grafit, не сетевая песочница сторонних программ.

### Обслуживание

- `grafit doctor` проверяет службы, установку, доступность моделей и индексов.
- `grafit backup /private/grafit.zip` сохраняет настройки и индексы. Для одних настроек —
  `--config-only`. Архив **не зашифрован**, содержит данные кода и пути; храните его закрытым.
  Восстанавливайте только собственные доверенные архивы через `grafit restore /private/grafit.zip`.
- `grafit update` — обновление пакета, контейнеров и управляемых инструкций. Есть
  `--package-only`, `--containers-only`, `--skip-instructions`. Редактируемую копию обновляйте из Git.
- `grafit migrate [--graph имя]` перестраивает несовместимые индексы; `grafit repair`
  восстанавливает повреждённые настройки и индексы (`--config-only` — без БД).
- `grafit uninstall` по умолчанию оставляет данные. `--purge` удаляет их.
- `restore`, `update`, `migrate`, `repair` и `uninstall` по умолчанию показывают план.
  **`--apply` выполняет изменения.** До замены модели, обновления или удаления сделайте резервную копию.

## Быстрый старт
```bash
grafit up                            # поднять FalkorDB + общий сервис эмбеддингов (docker)
cd /path/to/your/project
graphify .                           # построить graph.json (или `grafit load --build`)
grafit load                          # проиндексировать проект (имя графа = имя репо)
grafit query "как работает аутентификация по JWT"
grafit list                          # графы проектов в инстансе
```
Первый `grafit up` собирает образ `grafit-embed` и **запекает в него модель** (~2 ГБ,
разово, несколько минут). Дальше старт мгновенный.

## Рабочее дерево и оркестраторы (0.3)

- После правок: `grafit check-changes . --base HEAD --budget-ms 5000` или MCP
  `grafit_check_changes`. Сравнивает новые объявления в том числе в untracked-файлах
  между собой, с изменённым кодом и графом по форме и назначению. Смотрите `partial`,
  причины пропусков и `unchecked`: пропуск не означает отсутствие дубля. Для одной функции
  используйте `grafit_similar`; его `budget_ms` по умолчанию 10000. При нехватке времени
  очередь отменяет оставшиеся пакеты, но уже запущенный вызов ONNX не прерывает.
  `grafit_review_diff` работает из подкаталога и без графа (тогда зависимости неполны).
- `grafit compare-projects api=../api web=../web` ищет копии между рабочими деревьями.
  `grafit interfaces api=../api web=../web` сверяет маршруты, явные привязки портов,
  ключи конфигурации и копии скриптов. Это статические подсказки, не проверка развёртывания.
  В `grafit_interfaces` передайте `cross_project_only=true`, чтобы исключить локальные вызовы,
  `kinds` — список видов из `summary`, `offset` — значение `next_offset`. Для неполного
  отчёта смотрите `partial_reasons`. В `grafit_contracts` запрос по маршруту может вернуть
  `kind=provider`: обработчик найден, вызов клиента не подтверждён.
- Поддержаны Bash, PowerShell, AWK, jq, SQL, разделы Markdown, YAML, Dockerfile,
  Nginx и systemd. Поиск `kind=automation` включает shell, PowerShell, AWK, jq, Dockerfile,
  systemd и код в scripts, deploy, ci, hooks и automation. Для инструкций агентов, скрытых
  хуков и CI задайте `GRAFIT_AUTOMATION=1` при индексации и обновлениях. История `.opencode/tasks`
  и `.scratch` в слой не входят. `grafit task-index ID --query слово` работает отдельно
  по `.scratch/ID`; `grafit doc-check` ищет противоречия между комментариями и кодом.
- `grafit active --workspace projects.json --offline` читает задачи и маски `scope.txt`
  с исключениями. Шаблоны `_env.example` разрешены, ошибки импорта отдельных масок
  попадают в `unresolved`, не отменяя остальные задачи. Без `--offline` команда добавляет
  графы по совпадению корня, явное поле `graph`
  разрешает неоднозначность. Пути относительно JSON. Для другой схемы используйте
  `--adapter map.json` или `GRAFIT_ADAPTER`: например,
  `{"projects":"services","id":"key","path":"directory","active":"pipeline/active.json","items":"jobs","files":"scope.files"}`.
  `grafit dashboard --format rustel --status status.json --output merged.json` принимает
  SSE на stdin и публикует отдельный снимок, не редактируя исходный status.json.
- `grafit list --drift --sizes --json`, `list --stale`, `list --orphan` разделяют
  изменения кода и документации, показывают временные копии. Для межпроектного поиска
  их нужно включить явно (`include_temporary=true`). `grafit drop NAME` и
  `grafit auto-cleanup --days 30` показывают план; удаление — только с `--apply`.
  Недоступные каталоги и графы без регистрации скрыты по умолчанию: `list --all` покажет
  всё, `list --orphan` — причины. `grafit auto-cleanup --enable --days 30 --apply` сохраняет
  для выбранной БД автоматическую очистку после `refresh --all-stale`. Удаляются только
  исчезнувшие временные копии с достаточно старой сборкой, не чужие графы. `--dry-run`
  у refresh не удаляет ничего. Отключить: `grafit auto-cleanup --disable --apply`.
- `grafit instructions . --check --json` сверяет версии, `--include` выносит управляемые
  правила в `.grafit/`. При активных задачах изменения откладываются. Проверить очередь:
  `grafit instructions --pending --all`; применить вручную — добавить `--apply`.
  `grafit instructions --watch --all` обслуживает очередь с явным согласием `--auto-apply`.
  `--trailer` выдаёт строки для ручного коммита. Сам Grafit не коммитит.
- `grafit readiness --client claude --role implementer --json` различает настройки,
  доступность сервера и подтверждение из сессии (`--session` и `--evidence`).
  Для основного чата Claude используйте `--role default`. `GRAFIT_TOOLS=orchestrator`
  выбирает инструменты MCP, а не роль Claude. Роли субагентов задаются в `.claude/agents/`.
  Статус `unmanaged` означает, что Grafit распознал правила, но не управляет их обновлением.
  `grafit readiness --smoke --json` запускает изолированный FalkorDB, индексацию и MCP
  по stdio. Нужны extra `native` и локальный кэш модели (`GRAFIT_SMOKE_CACHE`,
  `GRAFIT_SMOKE_MODEL`); без них обновление с проверкой не переключает версию.
- `grafit analytics --project api --handoffs PATH`, `grafit handoff --project api` и
  вкладка качества показывают причины ошибок, задержки, сигналы полезности и версии.
  Сохранять реальные запросы для регрессий можно только по явному согласию
  (`GRAFIT_QUERY_CORPUS=1`). `grafit regression --corpus queries.json --save before.json`,
  затем `--baseline before.json` вместо `--save`: падение больше `--max-drop` даёт exit 1.
## Подключение к проекту (runbook'и)
Пошаговые инструкции по настройке в другом проекте на той же машине:
- **Claude Code** (полный цикл: graphify-сборка + grafit MCP + сохранение изменений в граф
  через git-хук) — [`docs/setup-for-claude-code.md`](docs/setup-for-claude-code.md).
- **opencode** (подключить MCP **только для чтения**; граф ведёт Claude Code) —
  [`docs/setup-for-opencode-readonly.md`](docs/setup-for-opencode-readonly.md).
- **Веб-интерфейс графа** (FalkorDB Browser на :6400, что вводить при входе) —
  [`docs/falkordb-browser.md`](docs/falkordb-browser.md).

## Общий сервис эмбеддингов (`grafit-embed`)
Чтобы модель не грузилась в RAM в каждый процесс (по копии на агента/MCP-клиента),
`grafit up` поднимает контейнер **`grafit-embed`** на `127.0.0.1:6401`: модель в памяти
**один раз**, клиенты (MCP, `grafit load`, `grafit query`) считают вектор по HTTP.

- `grafit up` прописывает `embed_url` в `~/.grafit/config.json` — клиенты подхватывают
  автоматически. Переопределяется `GRAFIT_EMBED_URL=http://127.0.0.1:6401`.
- **Векторы идентичны** локальному fastembed (та же модель/реализация) → переиндексация
  не нужна; `make_embedder` использует сервис только если его модель совпадает с нужной.
- Фоллбэк: если сервис недоступен или модель не совпала — процесс честно предупреждает
  и грузит модель локально (рабочий режим ценой RAM в этом процессе).
- Сменить модель: `grafit up --rebuild-embed --embed-model <name>` (затем перезалить
  проекты тем же `--model`, чтобы индекс совпал). Пропустить сервис: `grafit up --no-embed`.

### Агенту установки: ускорение и лимиты

1. `grafit hardware` покажет доступные устройства и провайдеры. Проверьте, что GPU доступен
   именно из нужного окружения. Для NVIDIA в Docker нужны драйвер и NVIDIA Container Toolkit;
   для AMD — совместимый ROCm, `/dev/kfd` и `/dev/dri`. На Apple Silicon используется
   нативный CoreML при доступном провайдере, не GPU Linux-контейнера.
2. `grafit up --gpu auto` выбирает доступный вариант с запасным CPU. Можно явно указать
   `--gpu cpu|nvidia|amd|apple`. Пример ограничения ресурсов:
   `grafit up --gpu nvidia --threads 4 --batch-size 16 --ram-mb 8192 --vram-mb 4096`.
   Нули — автоматический выбор; VRAM ограничивается возможностями провайдера.
   Менять Dockerfile вручную не нужно. При переходе со старого ручного запуска сначала
   освободите порт 6401. `grafit up` может пересоздать контейнер эмбеддингов.
3. Проверьте `curl -fsS http://127.0.0.1:6401/health` и реальный провайдер после запроса.
   Обнаружение видеокарты само по себе не доказывает, что модель выполняется на GPU.
   Для сравнения хранения FP32/FP16/int8 и потери качества используйте
   `grafit vector-bench --graph имя --limit 512` или `--input vectors.npy`.
   Это измерение на выборке, а не изменение формата рабочего индекса.

`grafit refresh --all-stale` готовит проекты параллельно. `grafit indexing limits --jobs 2
--cpu 4 --ram-mb 8192` задаёт число подготовок, ограничение CPU и адресного пространства
**на процесс**, а не на всю машину. `GRAFIT_MAX_LOADS` ограничивает параллельные загрузки.
`grafit indexing status --json` — прогресс этапа, скорость и прогноз в секундах.
`grafit indexing pause` / `grafit indexing resume` ставят операции на паузу и продолжают
их на контрольных точках. После аварии повторите исходную команду загрузки: используются
только совместимые сохранённые результаты. Неизменённый код в рабочих копиях Git
может переиспользовать результаты анализа; у каждого дерева остаётся свой граф.

### Фиксация версии (детерминизм векторов)
Вектора зависят не от имени модели, а от **версии fastembed** (пример: e5-large сменил
CLS→mean pooling между версиями). Поэтому fastembed **запинен точно** (`==0.8.0`) в трёх
местах, которые обязаны совпадать: `pyproject.toml`, `Dockerfile.embed`, `PINNED_FASTEMBED`
в `grafit/cli.py`. Дополнительная защита от дрейфа:
- `grafit load` пишет версию fastembed индекса в `config['fastembed']`;
- `/health` сервиса отдаёт свою версию fastembed;
- `make_embedder` использует сервис только если **совпадают и модель, и версия** — иначе
  предупреждает и грузит локально, не подмешивая несовместимые вектора в индекс.

Меняешь пин fastembed — обнови все три места и перезалей проекты `grafit load --no-cache`
(хеш кэша = `sha1(model+text)`, версию fastembed не учитывает).

## MCP — использование во всех чатах
Запуск сервера: `grafit mcp` (stdio). Подключение в Claude Code:
```json
{ "mcpServers": { "grafit": { "command": "grafit", "args": ["mcp"] } } }
```
Проект определяется по текущей папке клиента или параметром `project` (имя графа).
После обновления перезапустите MCP-клиент и выполните `grafit load --force` на свежем
`graphify-out/graph.json`: новые связи и встроенные языки требуют переиндексации.

- **`grafit_context(question, token_budget=4000)`** — JSON с реализациями, соседями,
  тестами, оценкой риска и контрактами файлов. `detail="outline"` — карта без кода,
  `evidence` — связи и тесты, `full` — с кодом. Передавайте `ref` уже полученных
  элементов в `seen`: неизменённые данные того же уровня не вернутся второй раз.
  `GRAFIT_TOKENIZER` — путь к локальному Hugging Face `tokenizer.json` модели клиента.
  Можно передать `model` явно или в MCP `_meta["grafit/model"]`: поиск локального
  `~/.grafit/tokenizers/<model>/tokenizer.json` или кэша Hugging Face без скачивания.
  С токенизатором лимит измеряется в токенах, иначе в байтах UTF-8 (`budget_unit`).
  Бюджет относится к JSON без транспортной обёртки; `truncated` — неполный ответ.
  `session` хранит карту, `grafit_resume(session, project)` передаёт её другому агенту.
  `delta=true` исключает известные узлы; `removed` значит «вышло из выборки», не «удалено из кода».
  `compact=true` заменяет повторяющиеся строки индексами таблицы `strings`.
  `role=planner|implementer|reviewer|tester` определяет приоритет сведений при нехватке места.
  `cost` различает подсчёт и оценку, указывает повторы и исключённый объём исходников.
- **`grafit_preflight`** — одна проверка перед созданием (`action=create`, `description`, `file`)
  или изменением (`action=modify`, `symbol`). Например:
  `grafit analyze preflight --json '{"action":"modify","symbol":"OrderService","role":"tester"}'`.
- **`grafit_architecture_check`** — выберите `kinds`: `fields`, `config` (ключи без значений),
  `jobs`, `sql`, `boundaries`, `diagrams`. Параметр `rules` задаёт запрещённые связи, например
  `[{"name":"domain","from":"**/Domain/*","to":"*Repository"}]`; `diagrams` — маски
  Markdown/Mermaid и PlantUML внутри проекта. Для трассировки от поля передайте
  `source="field:OrderDto.Total"` в `grafit_data_flow`; `reverse=true` меняет направление.
  Анализ статический: динамический SQL, рефлексия и вычисляемые ключи могут быть не видны.
- **`grafit_assess`** — признаки переиспользования кандидатов поиска в рабочем diff.
  `duplicates=true` добавляет разбор возможных ложных дублей. Это не голоса пользователя.
  Только по его явной оценке вызывайте `grafit_confirm(confirmation_id, useful)`.
  В `grafit_usage` есть разрезы `versions`, `schemas` и отдельный `legacy`;
  `grafit_health` различает покрытие кода и других типов файлов.
- **`grafit_explain`, `grafit_impact`, `grafit_tests`, `grafit_trace`, `grafit_find_path`**
  принимают имя, `путь:символ`, `путь:строка:символ` или `@id:…` из поиска. Для одноимённых
  символов используйте точный селектор. `tests` различает прямые, косвенные и предполагаемые
  тесты (по умолчанию 3 перехода). `trace` отличает поток вызовов от связи через импорты.
- **`grafit_review_diff(base=\"HEAD\")`**, **`grafit_risk(symbol)`**, **`grafit_history(file)`** —
  затронутые символы и тесты, риск изменения, история и совместно меняющиеся файлы.
- **`grafit_patterns(question)`**, **`grafit_architecture(depth=2)`**, **`grafit_dead_code()`** —
  повторяющиеся зависимости реализаций, связи каталогов, кандидаты на удаление.
  Отсутствие входящих рёбер не исключает динамических вызовов.
- **`grafit_contracts(query, projects=[\"client\", \"service\"])`** — сопоставление HTTP, событий
  WebSocket, RabbitMQ, Kafka, MassTransit и DTO в локальных исходниках. Это гипотезы,
  не трассировка исполнения. Разбор контрактов повторно использует неизменённые файлы.
  `projects` вместо `project` поддерживают также поиск, `find_existing` и `context` (до 8 графов).
- **`grafit_batch(calls=[{\"tool\":\"tests\",\"arguments\":{\"symbol\":\"Foo\"}}])`** —
  до 10 включённых запросов чтения по порядку, отдельная ошибка на каждый.
- **`grafit_health()`**, **`grafit_status()`**, **`grafit_list_projects()`** — качество,
  свежесть и доступные проекты. **`grafit_feedback(question, node_id, useful)`** записывает
  в `~/.grafit/feedback.jsonl` хеш запроса, идентификатор, проект, время и оценку.
  `health` учитывает последний голос для пары запрос–узел; оценки не переобучают модель.
- **`grafit_dupes()`** — аудит кандидатов на дубли. Для поиска, навигации, дублей и статуса
  используйте `output=\"compact\"` или `output=\"json\"` вместо текста. В поиске страницы
  задаются `offset` и `k`, в `impact`, `contracts`, `dead_code` — `offset` и `limit`.

- **`grafit_find_existing(description)`** — ПЕРЕД написанием нового метода/класса/сервиса:
  опиши назначение словами → похожий существующий код со score (главный сценарий: не плодить
  почти-дубли, которые grep не находит из-за других имён).
- **`grafit_search(question, kind="prod")`** — разведка «где/как реализовано X». По умолчанию
  `kind=prod` (код без тестов/доков/генерёнки); `all|code|tests|docs|frontend|backend`.
  Один узел на `path:line`, reference-фрагменты скрыты, файл-узел уступает место классу/методу
  из того же файла, а из пары интерфейс↔реализация остаётся реализация с пометкой
  `↳ контракт: IFoo` (то же в `grafit_find_existing`). У каждого узла **score** (близость
  0..1) и вердикт: сильное / слабое / **«ничего похожего»** (такого кода, вероятно, нет).
  Фильтр отсёк всё — честный пустой ответ с подсказкой `kind=all`, а не подмена выдачи.
- **`grafit_similar(symbol, file=…)`** — с `file` символ читается из РАБОЧЕГО ДЕРЕВА (даже
  если его ещё нет в графе): проверка на приёмке, что новое не дублирует старое. `file` без
  `symbol` — все объявления файла, `base="HEAD"` — только новые/изменённые в diff; выдача по
  символам, чистые — одной строкой. Хук Claude Code с теми же кандидатами сразу после
  Write/Edit: `grafit hook install --claude` (см. docs/setup-for-claude-code.md §9a).
  Метод интерфейса и его реализация, база и override (вкл. явную реализацию `IFoo.Bar`),
  класс и его интерфейс — один контракт, в дубли не попадают.

В текстовых ответах поиска есть **строка свежести** (см. ниже); узлы из файлов, изменённых после
сборки, помечены `⚠ изменён после сборки`. Цитаты (`snippet`) сверяются с именем узла: если
по старому номеру строки имени нет — «строка сместилась» и где символ сейчас, а не чужой код.
Связи помечены: `─` структурная (из AST), `⋯ … (inferred)` — выводная (по смыслу).

`GRAFIT_TOOLS` — `all`, `core` (скрывает редкие), `planner`, `implementer`, `reviewer`,
`tester`, `orchestrator` или список `search,impact,…`. Это фильтр инструментов, не песочница.
`GRAFIT_USAGE_LOG=0` — выключить журнал `~/.grafit/usage.jsonl` (инструмент, проект, время,
мс, число результатов, длина и отпечаток запроса, отпечаток агента — без текста запроса).
`grafit_usage` показывает агрегаты, включая пустые ответы и возможные переформулировки
одним агентом в одном процессе. Для учёта задайте разный `GRAFIT_AGENT_ID` каждому клиенту.
`GRAFIT_STRONG_DIST` /
`GRAFIT_NONE_DIST` — пороги дистанции (0.175 / 0.20 для multilingual-e5-large).
При старте `grafit mcp` в фоне запускается `grafit refresh` своего проекта (только уже
залитого; не чаще раза в 10 мин на проект; старт и ответы не ждут) — `GRAFIT_MCP_REFRESH=0`
отключает. Отдельный systemd-таймер не нужен: хук + refresh при старте MCP покрывают и
пропущенные хуком коммиты; для проектов, где MCP давно не открывали, —
`grafit refresh --all-stale`.

### Планирование, ревью и тесты
Через CLI доступны те же операции чтения: `grafit analyze <имя без grafit_> --json '<объект>'`
или `--json -` для stdin. Примеры:

```bash
grafit analyze change_plan --json '{"question":"добавить фильтрацию заказов"}'
grafit analyze breaking_changes --json '{"projects":["api","web"],"base":"HEAD"}'
grafit analyze data_flow --json '{"source":"src/orders.ts:loadOrders","projects":["web","api"]}'
grafit analyze review_diff --json '{"mode":"branch","base":"main","head":"HEAD","scope":"scope.txt","spec":"spec.md"}'
grafit analyze test_selection --json '{"base":"HEAD","lcov":"coverage/lcov.info"}'
```

- `grafit_change_plan` — места правок, риски и проверки; `grafit_explain_feature` — ещё код
  и поток вызовов. `grafit_conventions(question)` выдаёт примеры, повторяющиеся зависимости и
  отклонения. `grafit_related_changes(files)` ищет частые сопутствующие правки за пределами списка.
- `grafit_breaking_changes` сравнивает первый проект с `base`, остальные берёт с диска.
  `base=""` отключает Git. Проверяются маршруты, поля, типы, nullable, обязательность и enum.
  Порядок развёртывания, циклы и список потребителей — повод проверить совместимость вручную.
- `grafit_data_flow` начинает обход в первом проекте, `reverse=true` идёт к источникам.
  Переходы по контрактам привязаны к файлу и строке; это не доказательство передачи значения.
- `grafit_review_diff`: `worktree` (по умолчанию), `staged`, `commit` (первый родитель → `base`),
  `range` (`base` → `head`), `branch` (от общего предка). Следуйте `next_offset` до `null`,
  проверяйте `truncated`: статическое сравнение зависимостей ограничено 512 файлами.
  Выдаёт перемещения, новые циклы, изменения сигнатур и неизменённых клиентов. `scope` —
  относительный путь к маскам (одна на строку, `!` запрещает); `spec` — к Markdown с AC и
  чекбоксами. Свидетельства из diff не означают, что критерий принят.
- `grafit_test_selection` работает по diff или списку `symbols`. Подбирает набор тестов по силе
  связей, для больших наборов — приближённо. Отсутствие прямой связи не доказывает пробел:
  для проверки изменённых строк и веток передайте свежий LCOV от того же состояния проекта.

### Внешние оркестраторы
Grafit не требует AgentSpace. Передавайте снимок задач в `grafit_orchestrate` или
`grafit orchestrate < tasks.json`. Состояние задач и запуск агентов остаются у клиента.
По умолчанию используются проекты из `grafit load`. Для отдельных локальных репозиториев
можно задать свой доверенный `projects.json` (пути относительно файла):

```json
{"projects":[{"id":"web","path":"./client"},{"id":"api","path":"./service"}]}
```

`tasks.json` — те же аргументы, что у MCP:

```json
{
  "projects":["web","api"],
  "tasks":[
    {"task":"route","agent":"backend","project":"api","files":["src/orders.ts"],"change":"signature"},
    {"task":"screen","agent":"frontend","project":"web","symbols":["src/cart.ts:loadOrders"],"depends_on":["route"]}
  ],
  "architecture":{"api":{"src":"OrdersApi"},"web":{"src/cart.ts":"CartScreen"}}
}
```

```bash
grafit orchestrate --workspace projects.json --offline < tasks.json
GRAFIT_WORKSPACE=/path/to/projects.json GRAFIT_TOOLS=orchestrator grafit mcp
```

До 8 проектов, 32 задач и 128 целей. `change`: `edit`, `read`, `signature`, `add`, `rename`
или `delete`. `offline=true` не подключается к БД: доступны совпадения по файлам и
заявленным символам, контракты и сравнение реализаций, но не обход графа.
Для обхода нужны графы с совпадающими именами и путями. Файл проектов задаёт оператор,
а не аргумент MCP. `GRAFIT_WORKSPACE` применяется к оркестрации, контрактам, проверке
совместимости и межпроектному потоку; обычный поиск использует реестр Grafit.

`shared` и `conflicts` показывают пересечения и риск конфликтов, `dependencies` —
зависимости задач, `impact` — карту влияния до запуска, `duplicates` — похожие реализации,
`indexes` — состояние графов, `agents` — сведения об исполнителях. Статистика вызовов
`usage` добавляется только с `usage=true` или `--usage` (идентификатор `agent` должен
совпасть с `GRAFIT_AGENT_ID`). `architecture` сопоставляет самый длинный префикс пути
с ID модуля существующей схемы. `overlay.nodes` и `overlay.edges` — данные для её подсветки,
`overlay.mermaid` — отдельная схема. Проверяйте `truncated` перед выводом об отсутствии рисков.

### Навигация по графу (без эмбеддингов)
Направленный обход типизированных рёбер — для работы перед изменением:
- **`grafit_tests(symbol)`** — какие тесты связаны с символом (зови ПЕРЕД правкой).
- **`grafit_impact(symbol)`** — что сломается при изменении: входящие зависимости,
  сгруппированы по `tests/frontend/backend/contract/docs`.
- **`grafit_trace(source, target="", with_references=False)`** — поток вперёд (endpoint →
  handler → service → …) деревом; с `target` — кратчайший путь `source→target`.

### Поиск дубликатов кода (для рефакторинга)
Сравнение узлов по вектору (код→код, в отличие от `grafit_search` запрос→код): близкие вектора =
похожий по смыслу код — кандидаты на общий хелпер / extract-method. score — косинусная
ДИСТАНЦИЯ (0 = идентично). Шум отсекается: self, generic/framework-методы (`.Handle()`),
символы из ТОГО ЖЕ файла (co-location), графово-связанные и именные семьи (`XCommand` ↔
`XCommandHandler`/`XCommandValidator`), file-узлы и записи из `.csproj`/конфигов.
- **`grafit_similar(symbol)`** — что в проекте дублирует ВОТ ЭТОТ символ (зови перед тем, как
  писать новую функцию или выносить общий код). `threshold` — макс. дистанция (дефолт 0.10).
- **`grafit_dupes()`** — глобальный скан копипаста по проекту: межфайловые не-связанные пары
  кластеризуются транзитивно (`A~B, B~C ⇒ {A,B,C}`). `kind=prod` по умолчанию, `threshold` 0.06.
  `pairs=True` — плоский список ПАР вместо кластеров (не раздувается транзитивно).
- **Два сигнала у каждой находки:** `dist` (косинус — семантика) и Jaccard шинглов исходника —
  помечает `копипаст` (буквально тот же текст, сливать почти наверняка) vs `семантика` (похожая
  логика, другой текст — решать). Кластеры одинакового метода с членом-интерфейсом помечаются
  `реализации контракта → extract base/template method`; сортировка по «выгоде» (размер×тесность),
  в шапке — гистограмма дистанций для подбора порога.
- Оба: `rerank=True` добивает кросс-энкодером (отодвигает структурно-похожие, но разные по
  смыслу пары). CLI: `grafit similar <symbol>` и `grafit dupes [--pairs]`.

Резолв имени предпочитает определение (точное имя → не-тест → код; `Foo`, `Foo()` и `.Foo()`
эквивалентны); при неоднозначности сообщает число кандидатов. Обход capнут (`node_cap`),
усечение всегда помечается `(+N ещё)`.

**Convention-деривация** (без LLM, без перезаливки): часть связей graphify не извлекает
(DI, MediatR, тест-naming). grafit добавляет их по конвенциям имён на query-time, помечая
`(by naming)` / inferred (стор не засоряется): `X ↔ XTests` (`tested_by`),
`XCommand/XQuery ↔ XCommandHandler` (`handled_by`/`handles`), `IFoo ↔ Foo` (`impl_of`).

`find_path`/`trace --to` **достраивают маршрут** через эти конвенции, когда прямого ребра нет
или оно меняет направление (помечают `(мост: <тип> by naming)`):
- `LoginCommandHandler → IJwtTokenService → JwtTokenService` (`impl_of`: на интерфейсе
  направление `references`↔`implements` меняется, directed shortestPath сам не пройдёт);
- `AuthController → .Login() → LoginCommand → LoginCommandHandler` (`handled_by`: ребра
  `mediator.Send(LoginCommand)` → handler в графе нет);
- `AuthProvider() → AuthProvider.tsx → getAccessToken()` (`in_file`: import-рёбра живут на
  узле-файле, а не на символе/компоненте — мост подхватывает файл резолвнутого символа).

Если и мост не помог, отдаётся **fallback**: связанные символы по конвенциям и ближайшим
references/imports вместо «не найдено».

## Веб-панель и интеграция с оркестратором

`grafit ui` → `http://127.0.0.1:6402/`. Для ограничения карты укажите `--project имя`
несколько раз. Доступны поиск с исходниками, движение данных, дубли, сравнение ревизий,
полнота индекса, нагрузка и прогресс. Предпросмотр обязателен перед применением настроек.
Выбор модели относится к следующей ручной индексации: он не подменяет векторы уже
работающих графов. Пауза и модель общие для всей установки. Панель предназначена для
доверенного локального компьютера, не выставляйте её наружу через прокси.

`grafit serve --access /private/access.json` запускает отдельный API на `127.0.0.1:6403`.
Для внешнего адреса обязательны `--listen`, `--cert` и `--key` (TLS). Файл прав содержит
только имена графов из `grafit list` и SHA-256 случайных высокоэнтропийных токенов:
`{"workspaces":{"billing":{"projects":["api","shop"],"read_sha256":[],"write_sha256":[]}}}`.
Заполните массивы 64-значными hex-хешами (нижний регистр, без перевода строки в исходном
токене). Пустой набор прав недействителен. Каждый токен закреплён за одним workspace;
права перечитываются при запуске. Не передавайте сам токен в URL или настройках проекта.

Например, AgentSpace может вызывать API без зависимости от внутреннего устройства Grafit.
Префикс `/api/v1/`, заголовок `Authorization: Bearer <токен>`, для POST — `Content-Type: application/json`.

| Метод и путь | Назначение |
|---|---|
| GET `status`, `map` | Назначенные графы, прогресс и связи по контрактам |
| POST `search`, `flow`, `architecture`, `contracts` | `project` и необязательные дополнительные `projects`, всего до восьми; `question`, `source`, `kinds`, `query` соответственно |
| POST `plan`, `impact`, `tests`, `risk` | `project` и `question` для плана, `symbol` для остальных |
| POST `dupes`, `health`, `review` | `project`; для сравнения — `base`, `head`, `offset` |
| POST `orchestrate` | Разовая оценка по `project`, `projects`, `tasks` как в MCP; `offline=true` без БД |
| GET `tasks` | Активные задачи, рекомендательные брони, конфликты, порядок и группы параллельного запуска |
| POST `tasks` / DELETE `tasks/{id}` | Создать или заменить задачу / снять бронь. Нужен write-токен |
| GET `events` | SSE, продолжение через `Last-Event-ID` или `?after=N` |

Пример регистрации: `{"id":"price","project":"api","agent":"dev","files":["src/prices.ts"],"contracts":["GET /prices"],"context":["src/types.ts"],"depends_on":[],"ttl":3600}`.
`ttl` в секундах, максимум неделя. Обновляйте запись до истечения TTL; повторная подача
фиксирует свежий контекст. События `task_created`, `task_updated`, `task_expired`,
`task_removed`, `dependency_changed`, `context_stale` приходят как JSON. Проверка изменений
идёт при чтении и во время SSE-подписки. Журнал ограничен: после долгого разрыва сначала
получите `tasks`. При работе с разными заказчиками разделяйте списки проектов; для
физической изоляции используйте разные `GRAFIT_HOME` и экземпляры БД. Ни один токен
внешнего API не даёт прав менять локальные настройки, модель или запускать установку.

## Разделение данных между проектами
Один FalkorDB, **один именованный граф на проект** (имя = basename git-репо, очищенное).
Реестр `~/.grafit/projects.json` ловит коллизии имён. Модель эмбеддингов общая
(`~/.grafit/config.json`), кэш — `~/.grafit/cache/`. Состояние переопределяется
переменной `GRAFIT_HOME`.

## Анализ исходников и обновление
- При наличии .NET SDK 8+ Roslyn разрешает вызовы C#, связи DI, MediatR, EF, сущностей и
  миграций. Сборка анализируемого проекта, его генераторы и NuGet не запускаются.
  Внешние типы могут не разрешиться; `*_inferred` — гипотезы. Без SDK остаётся базовый граф.
- React/Zustand: хуки, селекторы, чтение и запись полей верхнего уровня, возможная перерисовка.
  SQL: таблицы и колонки в SELECT, JOIN, INSERT, UPDATE и DELETE, в том числе во встроенном SQL.
  Динамические имена, сложные вложенные запросы и неоднозначные колонки могут быть пропущены.
- Первый `grafit load --force` обновляет схему. Затем при загрузке сравниваются отпечатки;
  малая дельта применяется транзакцией. Большая дельта, смена модели, несовпадение ревизий,
  `--force` или `--no-cache` требуют полной замены графа.
- `grafit up --rebuild-embed` активирует приоритет поиска между пакетами индексации
  (пересоздаёт контейнер сервиса). Кэш векторов запросов и поиска разделяется процессами
  одного пользователя: `~/.grafit/query-cache`, AES-GCM, до 64 МиБ, 15 минут. Ключ хранится
  рядом; это не защита от доступа к аккаунту. `GRAFIT_QUERY_CACHE=0` отключает кэш.
  Явные оценки `grafit_feedback` влияют на гибридную выдачу для того же запроса и проекта.

## Проверка качества поиска
Встроены 200 поисковых задач по исходникам Grafit, date-fns, Json.NET и PostgreSQL,
по 50 на язык. Версии, ссылки и лицензии в `grafit/data/quality.json`. Сравниваются
косинус и повторное ранжирование на фиксированном пуле, не весь живой граф и HNSW.

```bash
grafit quality --check
grafit quality --model intfloat/multilingual-e5-large --model BAAI/bge-small-en-v1.5 --save baseline.json
grafit quality --model intfloat/multilingual-e5-large --baseline baseline.json --max-drop 0.02
```

`--check` проверяет корпус без моделей. Для короткого прогона — `--language SQL --limit 5`.
Используйте одинаковую выборку для сравнения. Для CI: код 1 — регрессия, 2 — ошибка.
Первая загрузка новой модели может потребовать сети.

## Ранжирование (конвейер `search.py`)
По умолчанию поиск объединяет вектор и лексику, расширяет русские термины, учитывает
точные имена и текст реализации. `score` — близость векторов, а не вероятность и не
итоговый порядок. Для сравнения: `grafit query --no-hybrid`, для кросс-энкодера — `--rerank`.
Вердикт и score лидера относятся к одной строке. По умолчанию слабый запрос можно
переформулировать автоматически (отключение: `--no-rewrite`). В запрос можно передавать
трассировку ошибки без секретов. `--exclude tests --exclude mobile` исключает области,
`--exclude 'path:legacy/*'` — маску. `--offset` и `-k` перелистывают результаты одного
снимка. `--rerank auto` использует настроенную модель для неоднозначных ответов;
`--rerank off` отключает её. В JSON поиска `sources` содержит стратегию каждой выборки.

В `~/.grafit/config.json` добавьте раздел `search`, сохраняя настройки индекса:
```json
{"search":{"projects":{"shop":{"dictionary":{"ЛК":["личный кабинет","AccountDashboard"]}}},
 "thresholds":[{"project":"shop","language":"ru","model":"intfloat/multilingual-e5-large",
                "strong":0.175,"none":0.20,"gap":0.013}],
 "reranker":"BAAI/bge-reranker-v2-m3"}}
```
Пороги задаются в **дистанциях** (меньше — ближе). Проверьте поддержку модели своим fastembed.
JS/TS в `server/` относится к backend, в `client/` — к frontend. В пакетах учитываются
зависимости, явно указать слой можно через `\"grafit\":{\"layer\":\"backend\"}` в `package.json`.

При загрузке Grafit ищет встроенные Python, SQL, Bash и HTML. Для подтверждённых рёбер
`calls_ts` нужен Node.js и TypeScript Compiler API. Путь к доверенному `lib/typescript.js`
задаётся через `GRAFIT_TYPESCRIPT` вне анализируемого дерева; пустая строка отключает этот
шаг. Без компилятора доступны обычные связи graphify. Эвристические связи не доказывают вызов.

Эталон с запросами, вызовами, тестами и отрицательными парами дублей:
`grafit eval --graph agentspace --golden grafit/data/agentspace.quality.json` из репозитория
Grafit. Смотрите `recall@5`, `mrr@10`, `calls.recall`, `tests.recall`, `false_positive_rate`
и число проверенных пар. Для своего проекта замените пути и запросы.

## Свежесть графа
Главный риск архитектуры «граф отдельно от кода» — молча устаревший граф. Поэтому
`grafit load` записывает в `~/.grafit/meta.json` git-коммит, на котором построен граф
(+ время, ветку, счётчики). Дальше:

- **`grafit status`** (CLI и MCP-инструмент `grafit_status`) — отчёт: на каком коммите граф,
  насколько HEAD ушёл вперёд, грязно ли рабочее дерево. `--all` — по всем графам.
- **Строка свежести** идёт шапкой к каждому ответу: файлы КОДА, изменённые после сборки
  (`git diff <коммит сборки>` + незакоммиченное), с учётом `.graphifyignore`. Коммиты только с
  доками граф устаревшим не делают. Мягко: `граф @ abc · HEAD +3 · изменены после сборки (2):
  a.cs, b.ts — их перепроверь; остальное актуально`. Тревога `⚠ … сильно отстал` — только при
  >30 файлах кода или >50 коммитах (`GRAFIT_STALE_ALARM_FILES` / `GRAFIT_STALE_ALARM_COMMITS`).
- Состояния: `fresh` · `dirty` (незакоммиченные правки) · `behind:N` · `diverged` (ребейз/
  другая ветка) · `unknown` (старый граф без метки / вне git).

## Авто-обновление графа (`grafit refresh`, `grafit hook install`)

`grafit watch . --debounce 2` следит за сохранениями до Ctrl+C, в том числе до коммита.
Снимок содержимого позволяет отличить последующие изменения от правок, уже попавших в граф.
`grafit cleanup` показывает зарегистрированные графы отсутствующих каталогов. Проверьте,
что каталог не на отключённом диске; `grafit cleanup --graph ИМЯ --apply` удаляет граф и
его регистрацию. Без `--apply` ничего не удаляется.
Цепочка: правки кода → graphify обновляет `graphify-out/graph.json` → `grafit load` заливает
его в FalkorDB → MCP видит свежие данные (коннект к БД на каждый запрос, рестарт не нужен).

- **`grafit refresh [path]`** — если граф отстал ПО КОДУ: `graphify update .` (без LLM; только
  если graph.json старше изменённых файлов) → `grafit load`. Узлы из файлов, позже попавших в
  `.graphifyignore`, инкрементальная пересборка не убирает — refresh это видит и делает
  `graphify update --force`. `--all-stale` — все графы из `meta.json` по очереди,
  `--min-commits N`, `--dry-run` — только план. Работает под `nice` (`--nice 10`).
- **`grafit hook install [path]`** — идемпотентно ставит в `post-commit` (с учётом
  `core.hooksPath`, относительного и абсолютного) блок после graphify-блока: фоновый
  `grafit refresh --after-hook` ждёт, пока graphify-хук перепишет graph.json, и заливает.
  Старые блоки (`# grafit-hook-start`/`# --- grafit-hook-start …` … `grafit-hook-end`, а также
  неразмеченный `if command -v grafit … fi`) распознаются и заменяются; копия хука —
  `.git/grafit/post-commit.bak`. `grafit hook uninstall` — убрать. Лог: `~/.cache/grafit-refresh.log`.
  Пропуск: `GRAFIT_SKIP_HOOK=1`.
- Конкуренция: на проект — один активный load (flock) + не больше одного отложенного
  догоняющего прохода (rerun); на машину — не больше `GRAFIT_MAX_LOADS` (по умолч. 1)
  одновременных заливок разных проектов (общий эмбед-сервис), ожидание до
  `GRAFIT_LOAD_LOCK_TIMEOUT` (7200 с).

Документация (LLM-семантика) обновляется отдельно: `/graphify --update` → `grafit load`.

## Порты
grafit поднимает контейнеры на уникальных хост-портах (127.0.0.1 only):
- **6399** — FalkorDB, данные/запросы (Redis-протокол). `--port` (CLI) / `GRAFIT_PORT` (MCP).
- **6400** — встроенный web-UI графа FalkorDB.
- **6401** — `grafit-embed`, HTTP `/embed` и `/health`. `GRAFIT_EMBED_URL` у клиентов.
- **6402** — `grafit ui`; **6403** — `grafit serve`. Изменить: `--http-port`.

Уникальны, чтобы не конфликтовать со стандартным Redis/FalkorDB на 6379 и dev-сервером на 3000.

## Память
Эмбеддинг крупных моделей на CPU ограничивайте `--threads` (по умолч. 4). Прогоны под
`ulimit -v` рекомендуются. Кэш эмбеддингов делает повторную заливку лёгкой (без модели).

## Команды
`grafit up [--no-embed --embed-model M --rebuild-embed]` · `grafit down` ·
`grafit load [path] [--build --model M --graph N --no-snippets]` ·
`grafit refresh [path] [--all-stale --min-commits N --dry-run]` · `grafit hook install|uninstall [path]` ·
`grafit query "…" [-k --neighbors --kind prod|code|tests|docs|all --snippet]` ·
`grafit status [--graph N --all]` · `grafit tests <symbol>` · `grafit impact <symbol>` ·
`grafit trace <source> [--to T --with-references --hops N]` · `grafit list` ·
`grafit eval [--golden file]` · `grafit mcp`

## Лицензия
MIT (см. `LICENSE`). FalkorDB — SSPLv1 (бесплатно для self-host).
