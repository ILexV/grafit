"""Пассивные гипотезы из тех же метаданных, что получает журнал MCP."""
from collections import OrderedDict
import json
from types import SimpleNamespace

import pytest

from grafit import common, feedback, feedback_signals, reports, telemetry


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path / 'local')
    monkeypatch.setattr(telemetry, '_previous', OrderedDict())
    monkeypatch.setattr(feedback_signals, '_recent', OrderedDict())
    monkeypatch.setenv('GRAFIT_AGENT_ID', 'private-agent')
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    monkeypatch.setenv('GRAFIT_FEEDBACK', 'local')
    monkeypatch.delenv('GRAFIT_TOKENIZER', raising=False)


def _call(tool, project='app', *, n=1, ms=10, result=None, error=None, **args):
    name = 'grafit_' + tool
    query = args.get('question') or args.get('description') or args.get('symbol')
    rec = dict(tool=name, project=project, ms=ms, n=n, ok=True, call_id='abc123')
    rec.update(telemetry.annotate(project, name, query, error=error, result=result))
    feedback_signals.observe(rec, args, result)


def _counts(project='app'):
    return feedback.summary(project)['implicit']


def test_rewrite_chain_broaden_and_exact_search_are_not_votes():
    for term in ('orders', 'totals', 'invoices', 'amounts'):
        _call('search', question=f'private calculate customer {term}')
    _call('search', question='private calculate customer amounts', kind='all', n=0)
    _call('explain', symbol='private.py:compute_total')
    _call('impact', symbol='private.py:compute_total')
    assert _counts() == {'reformulation': 3, 'repeated_reformulation': 1,
                         'prod_to_all': 1, 'empty_then_exact': 1}
    assert feedback.summary()['reports'] == 0 and reports.feedback_votes('app') == {}
    assert not (common.HOME / 'feedback.jsonl').exists()


def test_search_sequences_isolate_scope_agent_and_expire(monkeypatch):
    _call('search', question='first question', n=0)
    _call('explain', project='other', symbol='ComputeTotal')
    with monkeypatch.context() as m:
        m.setenv('GRAFIT_AGENT_ID', 'other')
        _call('search', question='first question', kind='all')
        _call('explain', symbol='ComputeTotal')
    _call('search', question='another area', kind='all', n=0)
    _call('search', question='@id:private')
    _call('search', question='third topic', n=0)
    later = feedback_signals.time.monotonic() + 121
    monkeypatch.setattr(feedback_signals, 'time', SimpleNamespace(monotonic=lambda: later))
    _call('explain', symbol='ComputeTotal')
    assert _counts('') == {'empty_then_exact': 1}


def test_pagination_requires_multiple_advances_in_one_query():
    _call('contracts', query='first', offset=0)
    _call('contracts', query='first', offset=10)
    _call('contracts', query='second', offset=20)
    _call('contracts', query='first', offset=10)
    assert not _counts()
    _call('contracts', query='first', offset=20)
    assert _counts() == {'repeated_pagination': 1}


def test_context_repeats_only_delivered_cards_and_resolves_compact_projects():
    def send(rows):
        result = json.dumps({'items': rows, 'strings': ['api', 'web'], 'session': 'private-session'})
        _call('context', 'api,web', question='private lookup', session='private-session', result=result)

    send([{'project': 0, 'ref': '1' * 24}, {'project': 1, 'ref': '2' * 24}])
    send([])  # seen и delta отфильтровали всё
    send([{'project': 0, 'ref': '3' * 24}, {'project': 1}])  # новые данные и обрезанная карточка
    assert not _counts('')
    send([{'project': 'web', 'ref': '2' * 24}])
    assert not _counts('api') and _counts('web') == {'repeated_context': 1}


def test_errors_timeouts_and_budget_overrun_are_distinct():
    _call('check_changes', result={'timed_out': True, 'errors': ['timeout'], 'partial': True})
    _call('similar', ms=80, budget_ms=50)
    _call('review_diff', ms=5100, result={'partial': True, 'graph_error': 'graph_missing'})
    _call('explain', error=PermissionError('private failure'))
    assert _counts() == {'error_timeout': 1, 'budget_exceeded': 2, 'slow': 1,
                         'error_graph_missing': 1, 'error_permission_denied': 1}
    _call('explain', project='other', error=PermissionError('private failure'))
    assert _counts('other') == {'error_permission_denied': 1}
    assert _counts('')['cross_project_error_permission_denied'] == 2


def test_parser_partials_follow_files_not_unrelated_projects_or_page_count():
    result = {'partial_reasons': {
        'front': [{'code': 'unbalanced_delimiters', 'files': ['private.ts', 'next.TS', 'lib.jsx']},
                  {'code': 'unreadable_source', 'files': ['missing.py']}],
        'api': [{'code': 'invalid_appsettings'}]}}
    _call('interfaces', 'api,front', result=result)
    _call('interfaces', 'api,front', offset=10, result={**result, 'offset': 10})
    _call('breaking_changes', 'api,front', result={'findings': [
        {'kind': 'parse_error', 'source': {'project': 'api', 'file': 'private.cs'}}]})
    _call('check_changes', 'api', result={'partial': True, 'unsupported': [
        {'reason': 'unsupported_language', 'file': 'file.private'},
        {'reason': 'no_declarations', 'file': 'secrets/private.py'}],
        'unchecked': [{'file': 'private.ts', 'reason': 'source_unavailable'}]})
    assert _counts('front') == {'parser_partial_ts': 1, 'parser_partial_jsx': 1}
    assert _counts('api') == {'parser_partial_cs': 1, 'parser_partial_other': 1}


def test_reuse_requires_new_call_evidence_and_deduplicates_review_and_assess():
    hit = {'query_hash': 'a' * 24, 'node_id': 'private-id', 'confirmation_id': 'private-ticket'}
    data = {'project': 'app', 'reuse': {'observed': 8, 'suggestions': [
        dict(hit, evidence='new_call'), dict(hit, evidence='new_call_inferred', node_id='private-2'),
        dict(hit, evidence='opened', node_id='private-3')]}}
    _call('assess', project=None, result=data)
    _call('review_diff', result=data)
    assert _counts() == {'reuse': 1, 'reuse_inferred': 1}
    assert reports.feedback_votes('app') == {}


def test_no_raw_queries_paths_error_details_or_agent_names_in_storage():
    _call('search', question='private query', n=0)
    _call('explain', symbol='private.py:compute_total', result='private code')
    _call('review_diff', result={'error': {'code': 'private_error', 'message': 'private exception'}})
    signals = _counts()
    assert signals == {'empty_then_exact': 1, 'error_unknown': 1}
    assert signals.keys() <= feedback_signals.SIGNAL_CODES
    for path in common.HOME.rglob('*'):
        if path.is_file():
            assert b'private' not in path.read_bytes()


def test_opt_out_no_recursion_and_inaccessible_storage(monkeypatch):
    for setting in ('GRAFIT_FEEDBACK', 'GRAFIT_USAGE_LOG'):
        with monkeypatch.context() as m:
            m.setenv(setting, '0')
            _call('search', question='private query', ms=6000, n=0)
    for tool in ('feedback', 'feedback_summary', 'feedback_verify', 'task_feedback', 'report', 'confirm'):
        _call(tool, error=TimeoutError())
    _call('explain', symbol='ComputeTotal')
    assert not common.HOME.exists()
    common.HOME.write_text('unavailable')
    _call('explain', error=TimeoutError())
    assert common.HOME.read_text() == 'unavailable'
