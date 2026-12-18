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
- Локально и бесплатно (FalkorDB SSPL self-host, эмбеддинги на CPU).

## Установка
```bash
uv tool install grafit-mcp           # или: pipx install grafit-mcp
uv tool install graphifyy            # экстрактор графа (нужен для `grafit load`)
```
Требуется Python 3.10–3.13 и Docker.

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

### Агенту установки: эмбеддинги на видеокарте NVIDIA
На новой машине **сначала проверь оборудование**. Вариант ниже — Linux x86-64,
Docker и NVIDIA с поддержкой CUDA 12.6. В виртуальной машине нужен проброс GPU.
Без совместимой карты (включая AMD и Apple Silicon) оставь штатный `grafit up` на CPU.
GPU ускоряет расчёт эмбеддингов, не Graphify, Roslyn или FalkorDB.

1. Установи драйвер и [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html),
   настрой runtime Docker. Проверь **обе** команды до установки Grafit:

   ```bash
   nvidia-smi
   docker run --rm --gpus all nvidia/cuda:12.6.3-cudnn-runtime-ubuntu24.04 nvidia-smi
   ```

2. Установи CLI как обычно. Меняется только контейнер сервиса: CUDA 12 + cuDNN 9,
   `fastembed-gpu` **вместо** `fastembed`, GPU-версия ONNX Runtime и `--gpus all`.
   Не смешивай CPU- и GPU-пакеты в одном окружении. Сверь версию `fastembed-gpu`
   с `PINNED_FASTEMBED` в `grafit/cli.py` и [матрицей ONNX Runtime](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html#requirements).
   Одна правка `Dockerfile.embed` не поможет: `grafit up --rebuild-embed` генерирует
   CPU-образ из `_DOCKERFILE_EMBED` в `grafit/cli.py`. Вместо правки исходников
   выполни из корня репозитория той же версии, что и CLI:

   ```bash
   grafit up --no-embed
   docker build -t grafit-embed:cuda -f - grafit <<'DOCKERFILE'
   FROM nvidia/cuda:12.6.3-cudnn-runtime-ubuntu24.04
   RUN apt-get update && apt-get install -y --no-install-recommends python3-venv ca-certificates \
       && rm -rf /var/lib/apt/lists/* && python3 -m venv /opt/venv
   ENV PATH="/opt/venv/bin:$PATH" FASTEMBED_CACHE_PATH=/models
   RUN pip install --no-cache-dir fastembed-gpu==0.8.0 onnxruntime-gpu==1.22.0 fastapi uvicorn
   WORKDIR /app
   COPY embed_server.py server.py
   CMD ["python","-c","import server,uvicorn; server._load(); p=server._model.model.model.get_providers(); print('ONNX providers:',p,flush=True); p[0]=='CUDAExecutionProvider' or exit('CUDA unavailable'); uvicorn.run(server.__getattr__('app'),host='0.0.0.0',port=8080)"]
   DOCKERFILE
   docker run -d --name grafit-embed-gpu --gpus all --restart unless-stopped \
     -p 127.0.0.1:6401:8080 -v grafit-embed-gpu-cache:/models \
     -e GRAFIT_EMBED_MODEL=intfloat/multilingual-e5-large grafit-embed:cuda
   export GRAFIT_EMBED_URL=http://127.0.0.1:6401
   ```

   На первом старте модель скачивается в том. Порт 6401 должен быть свободен:
   `--no-embed` не останавливает ранее запущенный CPU-сервис. Задай `GRAFIT_EMBED_URL`
   также в окружении каждого MCP-клиента (или `embed_url` в `~/.grafit/config.json`,
   сохранив остальные поля). Оставь ту же модель, что и при индексации.

3. Дождись запуска и проверь расчёт **до** массовой индексации:

   ```bash
   docker logs --tail 30 grafit-embed-gpu
   curl -fsS "$GRAFIT_EMBED_URL/health"
   curl -fsS -H 'Content-Type: application/json' -d '{"texts":["query: проверка CUDA"]}' \
     "$GRAFIT_EMBED_URL/embed" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["embeddings"][0]))'
   nvidia-smi
   ```

   В логе первым должен быть `CUDAExecutionProvider` **у сессии модели**, в `/health` —
   `ok`, `intfloat/multilingual-e5-large`, `fastembed` 0.8.0, размерность 1024; запрос
   должен вернуть длину 1024. Проверь память и загрузку GPU во время `grafit load`.
   Один ответ `/health` не доказывает работу CUDA: клиент при ошибке может перейти на CPU.
   Если провайдер не поднялся, проверь драйвер, доступ контейнера к GPU, cuDNN и VRAM.
   Для возврата на CPU останови `grafit-embed-gpu` и выполни `grafit up`. Для последующих
   запусков GPU используй `grafit up --no-embed` и `docker start grafit-embed-gpu`;
   `grafit down` сторонний контейнер не останавливает.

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
  С ним лимит измеряется в токенах, без него — в байтах UTF-8 (`budget_unit`).
  Бюджет относится к JSON без транспортной обёртки; `truncated` — неполный ответ.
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
`indexes` — состояние графов, `agents` и `usage` — статистику (идентификатор `agent` должен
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
