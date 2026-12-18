import os
import subprocess

import pytest

from grafit import contracts
from grafit.compatibility import analyze


def put(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def commit(root):
    for args in (('init', '-q'), ('add', '.'), ('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                                '-c', 'commit.gpgsign=false', 'commit', '-qm', 'base')):
        subprocess.run(['git', '-C', str(root), '-c', 'core.hooksPath=/dev/null', *args], check=True)


def test_git_api_changes_and_downstream_rollback_order(tmp_path):
    server, bus, ui = [tmp_path / p for p in ('server', 'bus', 'ui')]
    put(server, 'api.cs', '''app.MapGet("/orders/{id}", Get);
        public enum Status { Open, Closed }
        public record OrderDto(int Id, string? Name, Status State, string Label = "internal");''')
    put(server, 'credentials.cs', 'app.MapGet("/hidden", Secret);')
    put(server, 'obsolete.cs', 'public record DeletedDto(int Id);')
    commit(server)
    put(server, 'api.cs', '''app.MapPost("/orders/{id}", Get);
        public enum Status { Open }
        public record OrderDto(string Id, string Name, Status State, bool Urgent);''')
    (server / 'obsolete.cs').unlink()
    (server / 'credentials.cs').unlink()
    put(bus, 'gateway.ts', "fetch('/orders/3'); producer.send({topic: 'updates', messages: rows});")
    put(ui, 'client.ts', "consumer.subscribe({ topic: 'updates' });")
    roots = {'bus': bus, 'server': server, 'ui': ui}
    result = analyze(roots, project='server')
    assert result['commit'] and not result['warnings']
    changes = {(r['kind'], r.get('field')) for r in result['findings'] if r['contract'] == 'OrderDto'}
    assert {('type_changed', 'Id'), ('nullable_changed', 'Name'), ('enum_changed', 'State'),
            ('field_removed', 'Label'), ('field_added', 'Urgent')} <= changes
    assert any(r['kind'] == 'contract_removed' and r['contract'] == 'DeletedDto' for r in result['findings'])
    assert 'hidden' not in str(result) and 'internal' not in str(result)
    report = analyze(roots, 'GET /orders', project='server')
    stale, = [r for r in report['findings'] if r['kind'] == 'stale_consumer']
    assert stale['target']['file'] == 'gateway.ts'
    assert report['deploy_order'] == [['ui'], ['bus'], ['server']]
    assert [e['relation'] for e in report['traces'][-1]] == ['http', 'kafka']
    assert not analyze({'server': server}, 'GET /orders')['traces']
    assert analyze(roots, limit=1, offset=1, project='server')['findings'] == result['findings'][1:2]


def test_mirror_field_differences_and_ambiguous_producer(tmp_path):
    api, ui = tmp_path / 'api', tmp_path / 'ui'
    put(api, 'dto.cs', 'public record OrderDto(int Id, bool Enabled, string Title, string? Note);')
    put(ui, 'models.ts', '''interface OrderDto {
        id: number; enabled: string; title?: string; note: string; total: number;
    }''')
    roots = {'api': api, 'ui': ui}
    result = analyze(roots, 'OrderDto', base='')
    assert {(r['kind'], r['field']) for r in result['findings']} == {
        ('type_changed', 'Enabled'), ('required_changed', 'Title'),
        ('nullable_changed', 'Note'), ('field_missing', 'total')}
    put(api, 'another.cs', 'public class OrderDto { public required int Id { get; init; } }')
    assert {r['kind'] for r in analyze(roots, 'OrderDto', base='')['findings']} == {'ambiguous'}


def test_stale_mirror_requires_a_previously_matching_schema(tmp_path):
    api, ui = tmp_path / 'api', tmp_path / 'ui'
    put(api, 'dto.cs', 'public record InvoiceDto(int Id);')
    commit(api)
    put(api, 'dto.cs', 'public record InvoiceDto(string Id);')
    put(ui, 'types.ts', 'interface InvoiceDto { id: number }')
    roots = {'api': api, 'ui': ui}
    result = analyze(roots, 'InvoiceDto')
    stale, = [r for r in result['findings'] if r['kind'] == 'stale_consumer']
    assert stale['field'] == 'Id' and stale['target']['project'] == 'ui'
    assert result['deploy_order'] == [['ui'], ['api']]
    put(ui, 'types.ts', 'interface InvoiceDto { id: boolean }')
    assert 'stale_consumer' not in {r['kind'] for r in analyze(roots)['findings']}


def test_same_language_peer_still_expects_previous_integer_width(tmp_path):
    roots = {'billing': tmp_path / 'billing', 'export': tmp_path / 'export'}
    for folder in roots.values():
        put(folder, 'dto.cs', 'public record InvoiceDto(int Id);')
    commit(roots['billing'])
    put(roots['billing'], 'dto.cs', 'public record InvoiceDto(long Id);')
    result = analyze(roots, 'InvoiceDto')
    stale, = [r for r in result['findings'] if r['kind'] == 'stale_consumer']
    assert stale['target']['project'] == 'export'
    assert result['deploy_order'] == [['export'], ['billing']]


def test_controller_to_message_trace_and_cyclic_rollout(tmp_path):
    roots = {key: tmp_path / key for key in ('api', 'ui', 'audit')}
    put(roots['ui'], 'page.ts', "fetch('/api/Orders');")
    put(roots['api'], 'orders.cs', '''[Route("api/[controller]")]
        public class OrdersController {
            [HttpGet] public void Get() { bus.Publish(new OrderSeen()); }
        }''')
    put(roots['audit'], 'job.cs', 'class Sink : IConsumer<OrderSeen> {}')
    result = analyze(roots, 'GET /api/Orders', base='')
    assert any([e['contract'] for e in trace] == ['GET /api/Orders', 'OrderSeen'] for trace in result['traces'])
    put(roots['audit'], 'job.cs', 'class Sink : IConsumer<OrderSeen> { void Run(){ bus.Publish(new SeenCount()); } }')
    put(roots['api'], 'counter.cs', 'class Counter : IConsumer<SeenCount> {}')
    result = analyze(roots, 'OrderSeen', base='')
    assert result['cycles'] == ['api', 'audit']
    assert result['warnings']


def test_malformed_snapshot_and_unknown_syntax_are_not_deletions(tmp_path):
    put(tmp_path, 'dto.ts', "type OrderDto = { state: 'paid' | 'held'; count?: number }")
    commit(tmp_path)
    roots = {'p': tmp_path}
    put(tmp_path, 'dto.ts', "type OrderDto = { state: 'paid'; count: number }")
    result = analyze(roots)
    assert {r['kind'] for r in result['findings']} == {'enum_changed', 'required_changed'}
    assert 'paid' not in str(result) and 'held' not in str(result)
    put(tmp_path, 'dto.ts', 'type OrderDto = { count: number')
    assert {r['kind'] for r in analyze(roots)['findings']} == {'parse_error'}
    put(tmp_path, 'dto.ts', 'type OrderDto = { count: { x: number } }')
    assert {r['kind'] for r in analyze(roots)['findings']} == {'unknown'}


def test_transport_binding_is_scoped_case_sensitive_without_ws_collisions(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    put(a, 'producer.cs', '''channel.BasicPublish(exchange: "sales", routingKey: "paid", body: payload);
        producer.ProduceAsync("orders", batch);
        bus.Publish(new SaleCreated());
        channel.BasicPublish("", "orders", body);
        var send = await bus.GetSendEndpoint(new Uri("queue:replay"));
        producer.ProduceAsync("orphan", batch);
        producer.ProduceAsync("https://user:pw@host/secret", batch);''')
    put(b, 'consumer.cs', '''channel.QueueBind("billing", "sales", "paid");
        channel.BasicConsume("billing", handler);
        consumer.Subscribe("orders");
        class Sink : IConsumer<SaleCreated> {}
        endpoint.ReceiveEndpoint("replay", options);
        consumer.Subscribe("Orphan");''')
    roots = {'a': a, 'b': b}
    assert {(r['relation'], r['source']['line'], r['target']['line']) for r in contracts.links(roots)} == {
        ('rabbitmq', 1, 2), ('kafka', 2, 3), ('masstransit', 3, 4), ('masstransit', 5, 5)}
    result = analyze(roots, base='')
    assert {(r['relation'], r['contract']) for r in result['findings'] if r['kind'] == 'missing_consumer'} == {
        ('rabbitmq', 'orders'), ('kafka', 'orphan')}
    assert 'secret' not in str(result)
    assert analyze(roots, query='sales', base='')['deploy_order'] == [['b'], ['a']]


def test_project_cache_skips_walk_and_invalidates_on_edit_add_delete_ignore(tmp_path, monkeypatch):
    roots = {'svc': tmp_path}
    put(tmp_path, 'producer.ts', "producer.send({ topic: 'one' });")
    f = put(tmp_path, 'sub/sink.ts', "consumer.subscribe({topic: 'one'});")
    ignore = put(tmp_path, '.graphifyignore', 'other/\n')
    assert contracts.links(roots)[0]['contract'] == 'one'
    with monkeypatch.context() as ctx:
        ctx.setattr(contracts, '_walk', lambda *a: pytest.fail('Повторный обход неизменённого дерева'))
        assert analyze(roots, 'one', base='')['traces'] == []
        assert contracts.links(roots, 'one')[0]['target']['file'] == 'sub/sink.ts'
    st = f.stat()
    f.write_text("consumer.subscribe({topic: 'two'});")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert contracts.links(roots) == []
    added = put(tmp_path, 'sub/new.ts', "consumer.subscribe({topic:'one'});")
    assert contracts.links(roots)[0]['target']['file'] == 'sub/new.ts'
    ignore.write_text('sub/\n')
    assert not contracts.links(roots)
    ignore.unlink()
    assert contracts.links(roots)[0]['target']['file'] == 'sub/new.ts'
    added.unlink()
    assert analyze(roots, base='')['findings'][0]['kind'] == 'missing_consumer'


def test_rejects_out_of_scope_and_non_revision_arguments(tmp_path):
    roots = {'app': tmp_path}
    for base in ('--help', 'HEAD:credentials.cs', '../other', 'HEAD..branch'):
        with pytest.raises(ValueError):
            analyze(roots, base=base)
    with pytest.raises(ValueError):
        analyze(roots, project='../other')
    assert analyze(roots)['warnings']
