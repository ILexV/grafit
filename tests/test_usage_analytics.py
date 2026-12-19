"""Small, offline tests for Grafit's opt-in evaluation and usage reports."""
import argparse
import json
from types import SimpleNamespace

import pytest

from grafit import analytics, common, mcp_server, query_cache, reports, search, signals, telemetry
from tests.fakes import FakeGraph


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path)
    monkeypatch.setattr(common, 'load_registry', lambda: {})
    monkeypatch.setattr(common, 'load_meta', lambda: {})
    monkeypatch.setattr(mcp_server, 'USAGE_LOG', tmp_path / 'usage.jsonl')
    monkeypatch.setattr(telemetry, '_previous', telemetry.OrderedDict())
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    monkeypatch.setenv('GRAFIT_TOOLS', 'all')
    monkeypatch.setenv('GRAFIT_QUERY_CACHE', '0')
    monkeypatch.delenv('GRAFIT_QUERY_CORPUS', raising=False)
    monkeypatch.delenv('GRAFIT_TOKENIZER', raising=False)
    monkeypatch.delenv('GRAFIT_AGENT_ID', raising=False)


def _write(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))


def test_logged_tool_separates_returned_failure_exception_and_partial_result(tmp_path):
    @mcp_server._logged
    def grafit_search(project, question):
        if question == 'exception':
            raise mcp_server.MissingGraph('private detail')
        if question == 'partial':
            telemetry.degrade('fallback')
            return {'partial': True, 'items': ['private detail']}
        return {'error': {'code': 'invalid_base', 'message': 'private detail'}}

    with pytest.raises(mcp_server.MissingGraph):
        grafit_search(project='one', question='exception')
    grafit_search(project='one', question='partial')
    grafit_search(project='one', question='private query')
    grafit_search(project='two', question='private query')
    usage = analytics.dashboard(['one'])
    assert usage['calls'] == 3 and usage['errors'] == 2 and usage['degraded'] == 1
    assert usage['errors_by_tool'] == {'grafit_search': {'graph_missing': 1, 'invalid_base': 1}}
    assert usage['degradation_codes'] == {'fallback': 1}
    assert 'private' not in (tmp_path / 'usage.jsonl').read_text() + json.dumps(usage)
    assert telemetry.error_code(RuntimeError('Attempted to access undefined attribute: private')) == 'undefined_attribute'
    assert telemetry.error_code({'code': 'private detail'}) == 'internal'


def test_remote_queue_and_nested_db_are_not_counted_twice(monkeypatch):
    clock = iter([0., .1, .2, .25, .3, .4, .45])
    monkeypatch.setattr(telemetry, 'time', SimpleNamespace(perf_counter=lambda: next(clock)))
    with telemetry.capture() as outer:
        with telemetry.phase('ranking'):
            with telemetry.phase('embed'):
                telemetry.add_ms('queue', 80)
            with telemetry.phase('db'):
                with telemetry.capture() as inner:
                    telemetry.add_ms('queue', 500)
                    telemetry.degrade('timeout')
    assert outer.fields()['timings_ms'] == {'ranking': 200., 'db': 100., 'embed': 70., 'queue': 80.}
    assert not outer.fields()['degraded'] and inner.fields()['degraded']
    assert inner.fields()['timings_ms'] == {'queue': 500}


def test_version_comparison_tracks_quality_cost_and_degradation_without_legacy_bias(tmp_path):
    rows = [{'project': 'one', 'tool': 'grafit_search', 'ok': False}]
    for v, ms in [('0.2.0', 150), ('0.3.0', 500)]:
        rows.extend({'project': 'one', 'tool': 'grafit_search', 'grafit_version': v, 'ms': ms,
                     'output_tokens': ms, 'token_method': 'bytes/4', 'timings_ms': {'db': ms / 2}}
                    for _ in range(20))
    rows.extend([dict(rows[-1], project='one,two', ms=6000), dict(rows[-1], ms='bad', timings_ms=None)])
    _write(tmp_path / 'usage.jsonl', rows)
    vote = {'project': 'one', 'query_hash': 'a' * 64, 'node_id': 'private-id'}
    _write(tmp_path / 'feedback.jsonl', [dict(vote, useful=False, grafit_version='0.2.0'),
                                         dict(vote, useful=True, grafit_version='0.3.0')])
    data = analytics.dashboard(['one'])
    assert data['errors_by_tool']['grafit_search'] == {'unknown': 1}
    assert data['latency']['grafit_search']['samples'] == 40
    assert data['latency']['grafit_search']['phases']['db']['p95_ms'] == 250
    assert {d['metric'] for d in data['degradation']} == {'p50_ms', 'p95_ms'}
    diff, = data['comparisons']
    assert diff['p95_ms_delta'] == diff['tokens_per_call_delta'] == 350
    assert diff['precision_of_rated_delta'] == 1
    assert data['versions']['legacy']['tokens_per_call'] is None
    assert 'private-id' not in json.dumps(data)


def test_compact_handoff_and_usefulness_do_not_double_count_reruns_or_votes(tmp_path, monkeypatch):
    rows = [{'project': 'one', 'tool': 'grafit_tests', 'ok': False, 'error_code': 'timeout'}] * 4
    _write(tmp_path / 'usage.jsonl', rows)
    digest = reports.question_hash('private question')
    key = signals.reuse_id('one', digest, 'private-node')
    folder = tmp_path / 'signals'
    folder.mkdir(mode=0o700)
    _write(folder / 'reuse.jsonl', [{'project': 'one', 'pairs': [key]}] * 3)
    assert analytics.dashboard(['one'])['usefulness']['implicit']['reuse'] == 1
    reports.feedback_hashed('one', digest, 'private-node', True, reuse=True)
    reports.feedback('one', 'private question', 'other', True)
    reports.feedback('one', 'private question', 'other', False)
    reports.feedback('another', 'private question', 'other', True)
    pair = signals.duplicate_key('one', ('Run', 'a.py', 'L1'), ('Go', 'b.py', 'L1'), .93)
    token = signals.duplicate_ticket('one', pair)
    signals.confirm('one', token, True)
    signals.confirm('one', token, False)
    votes = analytics.dashboard(['one'])['usefulness']
    assert votes['implicit']['reuse'] == 0
    assert votes['explicit'] == {'rated': 2, 'reused': 1, 'useful': 1, 'rejected': 1, 'share': .5}
    assert votes['duplicates'] == {'rated': 1, 'false_positives': 1, 'share': 1}
    monkeypatch.setattr(common, 'graph_freshness', lambda _: {'state': 'dirty', 'code_changed': ['private.py']})
    summary = analytics.handoff('one')
    assert summary['warnings'] == {'timeout': 4} and summary['text'].count('timeout') == 1
    assert summary['index']['stale'] and summary['index']['code_changed'] == 1
    assert 'private' not in json.dumps(summary)


def test_unused_tools_require_session_evidence_and_respect_profile(tmp_path, monkeypatch):
    _write(tmp_path / 'usage.jsonl', [{'project': 'one', 'tool': 'grafit_search'}])
    role = {'tools': {'grafit_tests': {'runtime': 'verified'}, 'grafit_impact': {'access': 'denied'}}}
    def reasons():
        return {r['tool']: r['reason'] for r in analytics.dashboard(['one'], access=[role])['unused']}
    assert reasons()['grafit_tests'] == 'no_observed_demand'
    assert reasons()['grafit_impact'] == 'misconfigured'
    assert reasons()['grafit_status'] == 'access_unverified'
    assert 'grafit_search' not in reasons()
    monkeypatch.setenv('GRAFIT_TOOLS', 'search,impact')
    assert reasons()['grafit_tests'] == 'disabled_by_profile'
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '0')
    assert reasons()['grafit_tests'] == 'logging_disabled'


def test_handoff_analysis_deduplicates_iterations_not_distinct_tasks(tmp_path):
    root = tmp_path / 'tasks'
    for directory in ['completed/private-task', 'archive/private-task', 'other']:
        task = root / directory
        task.mkdir(parents=True)
        (task / 'handoff-qa.md').write_text('Grafit недоступен: private-name\nОшибка платежа\n')
        (task / 'handoff-qa-2.md').write_text('- `GRAFIT`  недоступен: private-name\n')
        (task / 'report.md').write_text('grafit timeout')
    outside = tmp_path / 'external.md'
    outside.write_text('grafit timeout')
    (root / 'handoff-qa.md').symlink_to(outside)
    (root / 'handoff.md').write_text('## Grafit\nне дубль, шум\n## Проверка\nОшибка платежа\n')
    result = analytics.analyze_handoffs([root])
    assert result['topics'] == {'unavailable': 2, 'noise': 1, 'rejected': 1}
    assert result['repeats'] == 4 and result['unique'] == 3 and result['skipped'] == 1
    assert 'private' not in json.dumps(result)


def test_encrypted_corpus_requires_opt_in_and_explicit_label(tmp_path, monkeypatch):
    hit = {'project': 'one', 'node_id': 'private-id', 'file': 'math.py', 'label': 'sum_invoices()'}
    text = 'private question'
    reports.feedback('one', text, 'private-id', True)
    signals.observe('one', text, [hit])
    assert not signals.captured_queries('one')
    monkeypatch.setenv('GRAFIT_QUERY_CORPUS', '1')
    signals.observe('one', text, [hit], kind='backend')
    signals.observe('one', 'unrated question', [hit])
    monkeypatch.setenv('GRAFIT_AGENT_ID', 'another-agent')
    assert signals.captured_queries('one') == [{'q': text, 'kind': 'backend', 'nodes': ['private-id']}]
    assert not signals.captured_queries('two')
    assert not any(text.encode() in p.read_bytes() for p in tmp_path.rglob('*') if p.is_file())
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '0')
    assert not signals.captured_queries('one')
    assert signals.duplicate_ticket('one', 'key') is None


def test_real_search_regression_uses_exact_path_disables_label_boost_and_fails_cli(tmp_path, monkeypatch, capsys):
    graph = FakeGraph([('target', 'ComputeInvoice()', 'code', 'billing.py', 'L1', .02)])
    db = SimpleNamespace(connection=SimpleNamespace(execute_command=lambda cmd: ['one']), select_graph=lambda _: graph)
    monkeypatch.setattr(common, 'connect', lambda *a: db)
    monkeypatch.setattr(common, 'use_layers', lambda _: None)
    monkeypatch.setattr(common, 'load_config', lambda: {'model': 'small', 'is_e5': False})
    monkeypatch.setattr(search, 'get_embedder', lambda cfg: object())
    monkeypatch.setattr(search, 'embed_query', lambda *a: [0.0])
    monkeypatch.setattr(query_cache, 'confirmed', lambda *a: pytest.fail('label leakage'))
    corpus, baseline = tmp_path / 'gold.json', tmp_path / 'baseline.json'
    data = {'project': 'one', 'queries': [{'q': 'ComputeInvoice', 'expect': 'billing.py:ComputeInvoice'}]}
    corpus.write_text(json.dumps(data))
    parser = argparse.ArgumentParser()
    analytics.register(parser.add_subparsers(dest='cmd'))
    def run(*options):
        args = parser.parse_args(['regression', '--corpus', str(corpus), *map(str, options)])
        args.fn(args)
    run('--save', baseline)
    assert json.loads(capsys.readouterr().out)['metrics']['recall@5'] == 1
    graph.nodes = [('other', 'ComputeInvoice()', 'code', 'wrong.py', 'L1', .02)]
    with pytest.raises(SystemExit) as failed:
        run('--baseline', baseline)
    assert failed.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report['misses'] == [1] and report['regressions'] == ['recall@5', 'mrr@10']
    assert report['comparison']['delta']['recall@5'] == -1
    assert 'ComputeInvoice' not in json.dumps(report) + baseline.read_text()
    data['queries'][0]['q'] = 'different'
    corpus.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='Baseline'):
        run('--baseline', baseline)
