"""Регрессии поиска по поведению, а не по тематике. Без базы и модели."""
from grafit import dupes, search
from tests.fakes import FakeGraph, _RS


class HybridGraph(FakeGraph):
    """Индексы могут не пересекаться. Лексика ищет токен в label/text без перевода."""
    def __init__(self, nodes, texts, indexed=(), edges=()):
        super().__init__(nodes, texts=texts)
        self.indexed = indexed
        self.edges = edges

    def query(self, q, params=None):
        if 'fulltext.queryNodes' in q:
            query = params['q']
            labels = query.startswith('@label:')
            words = query.removeprefix('@label:(').rstrip(')').split(' | ')
            return _RS([row for row in self.indexed
                        if any(w.rstrip('*') in row[1 if labels else 6].lower() for w in words)])
        if 'r.relation IN $rels' in q:
            return _RS([edge for edge in self.edges
                        if edge[1] in params['ids'] and edge[0] in params['rels']])
        return super().query(q, params)


def test_zoom_prefers_behavior_over_types_helpers_and_constructor():
    nodes = [('type', 'Frame', 'code', 'src/zoom.ts', 'L3', .12),
             ('ctor', '.constructor()', 'code', 'src/diagram.ts', 'L7', .125),
             ('helper', 'center', 'code', 'src/zoom.ts', 'L12', .14),
             ('hook', 'useZoomPan()', 'code', 'src/gesture.ts', 'L22', .18)]
    graph = FakeGraph(nodes, texts={
        'type': 'export type Frame = { zoom: ZoomState; gesture: Gesture; diagram: Diagram };',
        'ctor': 'constructor(private zoom: Zoom, private gesture: Gesture, diagram: Diagram) {}',
        'helper': 'function center(state: ZoomState) { return state.x / 2; }',
        'hook': 'export function useZoomPan() { const gesture = useRef<Gesture>(); } | Зум для схем',
    })
    result = search.search_ex(graph, [0.], 'где реализован зум двумя пальцами на схеме архитектуры')
    assert result['rows'][0][0] == 'hook'
    assert result['quality'] == 'weak'  # близкий тип не отдаёт свою уверенность лидеру
    assert any('BM25' in r for r in result['reasons']['hook'])
    assert search.search(graph, [0.], 'масштабирование пальцами', hybrid=False)[0][0] == 'type'


def test_expansion_finds_classifier_missing_from_vector_pool():
    nodes = [('chat', 'ChatNotice()', 'code', 'src/messages.tsx', 'L3', .13),
             ('answer', 'lastAnswer()', 'code', 'src/messages.tsx', 'L12', .15)]
    graph = HybridGraph(nodes, {
        'chat': 'function ChatNotice(waiting: Agent[]) { return <Badge />; }',
        'answer': 'function lastAnswer(messages) { return messages.at(-1); }',
    }, indexed=[('ask', 'asks_for_input()', 'code', 'src/status.ts', 'L30-L40', '',
                 "def asks_for_input(text):\n    last = text.strip()\n    return last.endswith('?')", 99)])
    question = 'как понять что агент ждёт моего ответа по последнему сообщению чата'
    result = search.search_ex(graph, [0.], question)
    assert result['rows'][0][0] == 'ask'
    assert result['rows'][0][7] is None  # full-text score не косинусная дистанция
    assert search.result_quality(result) == 'weak'
    assert result['scores']['ask'] > result['scores']['chat']
    assert search.search_ex(FakeGraph(nodes), [0.], question)['quality'] != 'strong'


def test_exact_name_beats_better_vector_and_survives_without_embedding():
    row = ('hit', '.SaveInvoice()', 'code', 'src/invoice.cs', 'L8', '', 'void SaveInvoice() {}', 12.)
    graph = HybridGraph([('x', 'CancelInvoice()', 'code', 'src/c.cs', 'L1', .09)], {}, [row])
    result = search.search_ex(graph, [0.], 'SaveInvoice', k=1)
    assert result['rows'] == [(*row[:7], None)]
    assert result['quality'] == 'strong' and 'точное имя' in result['reasons']['hit']
    assert search.result_quality({'best_dist': .25}) == 'none'


def test_script_compound_name_survives_crowded_index_and_respects_scope():
    class Scripts(FakeGraph):
        def query(self, q, params=None):
            # Обычный full-text и ANN заняты другими узлами, есть только индекс сигнатур.
            if 'terms' in (params or {}):
                parts = target[1].removesuffix('()').split('_')
                return _RS([target] if set(parts).intersection(params['terms']) else [])
            return super().query(q, params)

    nodes = [('safe:param:check:$1', 'check_role.$1', 'code', 'setup.sh', 'L3-L3', .09),
             ('wrong', 'check_role()', 'code', 'setup.sh', 'L3-L7', .11),
             ('copy', 'app_check_process_env()', 'code', 'other.sh', 'L2-L8', .12)]
    target = ('hit', 'app_check_process_env()', 'code', 'scripts/setup.sh', 'L9-L15', '',
              'app_check_process_env() | Bash function | scripts setup sh | code', 30.)
    graph = Scripts(nodes, texts={'copy': 'app_check_process_env() | Bash function | other sh | code'})
    question = 'где в setup.sh проверяют переменные окружения процесса'
    for kind in ('all', 'automation'):
        result = search.search_ex(graph, [0.], question, kind=kind)
        assert result['rows'][0] == (*target[:7], None)
        filtered = search.search(graph, [0.], question, kind=kind, exclude=['path:scripts/**'])
        assert filtered[0][0] == 'copy' and 'hit' not in {row[0] for row in filtered}
    assert not search.search(graph, [0.], question, kind='docs')


def test_script_function_beats_parameter_and_prefers_installation_over_other_copy():
    graph = FakeGraph([
        ('safe:param:guard:$1', 'verify_process_env.$1', 'code', 'install.sh', 'L3-L3', .10),
        ('copy', 'verify_process_env()', 'code', 'staging.sh', 'L1-L4', .11),
        ('hit', 'verify_process_env()', 'code', 'install.sh', 'L3-L6', .16),
    ])
    for question in ('как установщик проверяет окружение процесса',
                     'проверка переменных окружения процесса при установке'):
        assert search.search(graph, [0.], question, kind='automation')[0][0] == 'hit'
    result = search.search_ex(graph, [0.], 'verify_process_env() в staging.sh', kind='automation')
    assert result['rows'][0][0] == 'copy' and result['quality'] == 'strong'


def test_explicit_filename_promotes_top_level_code_without_a_matching_function():
    nodes = [(str(i), f'check_key_{i}()', 'code', f'other{i}.sh', 'L2', .10 + i / 1000) for i in range(8)]
    nodes.append(('script', 'install.sh script', 'code', 'scripts/install.sh', 'L1', .22))
    result = search.search_ex(FakeGraph(nodes), [0.], 'проверка ключа в Install.sh', kind='automation')
    assert 'script' in [row[0] for row in result['rows'][:5]]


def test_automation_distinguishes_react_hooks_from_script_hooks():
    graph = FakeGraph([('ui', 'useState()', 'code', 'frontend/src/hooks/useState.ts', 'L1', .10),
                       ('root', 'check()', 'code', 'hooks/check.ts', 'L1', .11),
                       ('ci', 'test()', 'code', 'ci/hooks/test.ts', 'L1', .12),
                       ('sh', 'run()', 'code', 'tools/hooks/run.sh', 'L1', .13)])
    assert {row[0] for row in search.search(graph, [0.], 'hooks', kind='automation')} == {'root', 'ci', 'sh'}
    assert search.search(graph, [0.], 'useState', kind='frontend')[0][0] == 'ui'


def test_explicit_interface_is_not_replaced_by_implementation():
    graph = FakeGraph([('impl', 'ReportService', 'code', 'src/ReportService.cs', 'L2', .14),
                       ('api', 'IReportService', 'code', 'src/IReportService.cs', 'L5', .19)])
    result = search.search_ex(graph, [0.], 'IReportService')
    assert result['rows'][0][0] == 'api' and result['quality'] == 'strong'


def test_vector_only_candidates_still_reranked_without_fulltext_index():
    from redis import ResponseError

    class NoIndex(FakeGraph):
        def query(self, q, params=None):
            if 'fulltext.queryNodes' in q:
                raise ResponseError('No full-text index')
            return super().query(q, params)

    graph = NoIndex([('type', 'FileMeta', 'code', 'src/meta.ts', 'L2', .14),
                     ('impl', 'send', 'code', 'src/io.ts', 'L8', .19)],
                    texts={'type': 'type FileMeta = { size: number }',
                           'impl': 'function send(file) { download(file); }'})
    result = search.search_ex(graph, [0.], 'скачать файл')
    assert result['rows'][0][0] == 'impl' and result['rows'][0][7] == .19


def test_graph_recovers_relevant_callee_but_not_noise_or_filtered_nodes():
    graph = HybridGraph([('caller', 'exportReport', 'code', 'src/run.ts', 'L1', .17)],
                        {'caller': 'function exportReport() { return save(); }'}, edges=[
        ('calls_ts', 'caller', 'save', 'save', 'code', 'src/export.ts', 'L5', '',
         'function save() { downloadBlob(file); }'),
        ('calls', 'caller', 'time', 'getTime', 'code', 'src/clock.ts', 'L6', '', 'return Date.now()'),
        ('calls', 'caller', 'test', 'downloadFile', 'code', 'tests/run.ts', 'L1', '', 'download()'),
    ])
    result = search.search_ex(graph, [0.], 'exportReport скачать файл', kind='prod')
    assert [r[0] for r in result['rows']] == ['caller', 'save']
    assert result['rows'][1][7] is None
    assert any('calls_ts' in r for r in result['reasons']['save'])


def test_bm25_uses_body_not_path_or_community_metadata():
    graph = FakeGraph([('one', 'prepare', 'code', 'src/payments.ts', 'L1', .16),
                       ('two', 'dispatch', 'code', 'src/work.ts', 'L8', .17)], texts={
        'one': 'prepare | return true; | src payments ts | invoice payments refund | code',
        'two': 'dispatch | return refund(invoice); | src work ts | code',
    })
    result = search.search_ex(graph, [0.], 'invoice refund')
    assert result['rows'][0][0] == 'two'
    assert not any('BM25' in r for r in result['reasons']['one'])


def test_similar_separates_related_code_and_keeps_real_copy_even_when_farther():
    body = ('function constrain(z, frame) { const { sheet, viewport } = frame; '
            'const rangeX = viewport.width - sheet.width * z.scale; '
            'return { x: Math.max(rangeX, Math.min(0, z.x)), y: z.y }; }')
    anchor = {'label': 'constrain', 'sf': 'src/hook.ts', 'loc': 'L8', 'text': body}
    graph = FakeGraph([
        ('fit', 'fitState()', 'code', 'src/math.ts', 'L12', .079),
        ('scale', 'clampScale()', 'code', 'src/math.ts', 'L6', .081),
        ('copy', 'bound()', 'code', 'src/copy.ts', 'L1', .085),
        ('far', 'layout()', 'code', 'src/view.ts', 'L3', .13),
    ], texts={
        'fit': 'function fitState(natural, viewport) { return Math.min(1, viewport.width / natural.width); }',
        'scale': 'function clampScale(scale, max) { return Math.min(max, Math.max(0.5, scale)); }',
        'copy': body.replace('constrain', 'bound'),
    })
    result = dupes.similar_to_text(graph, [0.], anchor, k=4)
    assert [r[0] for r in result['candidates']] == ['copy']
    assert [r[0] for r in result['near']] == ['fit', 'scale', 'far']
    out = '\n'.join(dupes.format_similar_text(graph, 'example', anchor, [0.], k=4))
    assert out.index('bound()') < out.index('связанный код') < out.index('fitState()')
    assert out.index('clampScale()') < out.index('за порогом') < out.index('layout()')


def test_indexed_symbol_does_not_call_a_topic_neighbor_a_duplicate():
    class SymbolGraph(FakeGraph):
        def query(self, q, params=None):
            if 'toLower(n.label)' in q:
                return _RS([('anchor', 'constrain()', 'code', 'src/hook.ts', 'L8')])
            if 'RETURN n.embedding' in q:
                return _RS([([0.],)])
            if 'RETURN n.text' in q:
                return _RS([('function constrain(z, size) { return center(z.x, size.width); }',)])
            if 'RETURN DISTINCT m.id' in q:
                return _RS([])
            return super().query(q, params)

    graph = SymbolGraph([('scale', 'clampScale()', 'code', 'src/math.ts', 'L6', .08)],
                        texts={'scale': 'function clampScale(x) { return Math.max(1, x * 2); }'})
    result = dupes.similar(graph, 'constrain')
    assert not result['candidates']
    assert [r[0] for r in result['near']] == ['scale']


def test_similar_preserves_renamed_locals_with_same_calculation():
    anchor = {'label': 'calc', 'sf': 'src/before.py', 'loc': 'L2',
              'text': 'def calc(x, y, z):\n    return (x + y) / (z - x)'}
    graph = FakeGraph([('copy', 'estimate()', 'code', 'src/after.py', 'L9', .06)], texts={
        'copy': 'def estimate(a, b, c):\n    return (a + b) / (c - a)',
    })
    result = dupes.similar_to_text(graph, [0.], anchor)
    assert [r[0] for r in result['candidates']] == ['copy']
