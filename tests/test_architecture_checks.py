import json

import pytest

from grafit import architecture_checks as checks, flow


def _project(root, files):
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    return {'app': root}


def test_field_route_crosses_orm_and_view_without_sibling_fields(tmp_path):
    roots = _project(tmp_path, {
        'Mapping.cs': '''
class Mapping {
    Order Save(OrderDto input) {
        return new Order {
            Price = input.Total,
            Note = input.Note
        };
    }
}
''', 'Models.cs': '''[Table("orders", Schema = "sales")]
class Order {
    [Column("amount")]
    public decimal Price { get; set; }
    public string Note { get; set; }
}
''', 'view.sql': '''CREATE VIEW invoice AS
SELECT amount AS value_due, note FROM sales.orders;'''})
    route = flow.trace({}, roots, 'app', 'field:OrderDto.Total')
    assert [(s['label'], s['file'], s['line']) for s in route['steps']] == [
        ('Order.Price', 'Mapping.cs', 5), ('sales.orders.amount', 'Models.cs', 3),
        ('invoice.value_due', 'view.sql', 2)]
    assert all(s['confidence'] == 'inferred' for s in route['steps'])
    inverse = flow.trace({}, roots, 'app', 'field:invoice.value_due', reverse=True)
    assert [r['label'] for r in inverse['steps']] == ['sales.orders.amount', 'Order.Price', 'OrderDto.Total']
    assert flow.trace({}, roots, 'app', 'field:OrderDto.Total', limit=1)['truncated']


def test_fluent_maps_bind_by_property_not_coincidental_column_name(tmp_path):
    roots = _project(tmp_path, {'Mapper.cs': '''
CreateMap<RequestDto, Customer>()
    .ForMember(d => d.Email, opt => opt.MapFrom(s => s.Address));
modelBuilder.Entity<Customer>().ToTable("people");
modelBuilder.Entity<Customer>().Property(p => p.Email).HasColumnName("email_addr");
void Insert(Customer c) {
    db.Execute("insert into logs(address, other) values (@Email, @Other)", c);
}
'''})
    route = flow.trace({}, roots, 'app', 'field:RequestDto.Address')
    assert {s['label'] for s in route['steps']} == {'Customer.Email', 'people.email_addr', 'logs.address'}
    assert route['steps'][0]['confidence'] == 'direct'


def test_mirrored_dto_fields_bridge_client_and_server_but_not_unrelated_projects(tmp_path):
    roots = {'client': tmp_path / 'client', 'api': tmp_path / 'api', 'unrelated': tmp_path / 'unrelated'}
    _project(roots['client'], {'checkout.ts': '''interface CheckoutDto { total: number }
function send(input: FormData) {
  const req: CheckoutDto = { total: input.sum };
}'''})
    _project(roots['api'], {'Order.cs': '''class CheckoutDto { public decimal Total { get; set; } }
class Save {
    void Run(CheckoutDto req, Order entity) { entity.Amount = req.Total; }
}'''})
    _project(roots['unrelated'], {'Other.cs': 'void Save(Order entity, Backup b) { b.Sum = entity.Amount; }'})
    forward = flow.trace({}, roots, 'client', 'field:FormData.sum')['steps']
    assert [(s['project'], s['label']) for s in forward] == [
        ('client', 'CheckoutDto.total'), ('api', 'CheckoutDto.Total'), ('api', 'Order.Amount')]


def test_procedure_call_outside_body_is_not_recursion(tmp_path):
    roots = _project(tmp_path, {'db.sql': '''CREATE PROCEDURE Refresh AS BEGIN
    SELECT total FROM orders;
END;
EXEC Refresh;''', 'Jobs.cs': '''class Jobs {
    void Run() { db.Execute(\"Refresh\", commandType: CommandType.StoredProcedure); }
}'''})
    calls = [r for r in checks.analyze(roots, kinds=['sql'])['items'] if r['relation'] == 'calls']
    assert {(r['source'], r['target'], r['line']) for r in calls} == {
        ('db.sql', 'Refresh', 4), ('Jobs', 'Refresh', 2)}


def test_keys_only_even_when_defaults_and_secret_like_values_exist(tmp_path):
    roots = _project(tmp_path, {'Billing.cs': '''class Billing {
 var s = config.GetSection("Mail").GetValue<string>("Host", "never-export");
 var cs = configuration.GetConnectionString("Primary");
 var x = _configuration["Retries:Max"];
 await featureManager.IsEnabledAsync("beta-checkout");
 // config["never-export"]
 var y = Environment.GetEnvironmentVariable("PRIVATE_TOKEN");
}''', 'ui.ts': '''const p = process.env.API_URL;
const s = "process.env.HIDDEN";
const a = import.meta.env['VITE_HOST'];
''', 'main.py': '''import os
os.environ.get('PER_PAGE', 'never-export')
os.getenv(dynamic_key)
''', 'Settings.java': '@Value("${cloud.region:never-export}") String region;'})
    report = checks.analyze(roots, kinds=['config'])
    assert {r['target'] for r in report['items']} == {
        'Mail:Host', 'ConnectionStrings:Primary', 'Retries:Max', 'beta-checkout', 'PRIVATE_TOKEN',
        'API_URL', 'VITE_HOST', 'PER_PAGE', 'cloud.region'}
    assert 'never-export' not in json.dumps(report)
    beta = checks.analyze(roots, kinds=['config'], query='BETA')['items'][0]
    assert (beta['source'], beta['relation'], beta['line']) == ('Billing', 'feature_flag', 5)


def test_job_registrations_do_not_echo_command_arguments(tmp_path):
    roots = _project(tmp_path, {'Jobs.cs': '''class Poller : BackgroundService {}
class Cleaner : IJob {}
services.AddHostedService<Poller>();
q.AddJob<Cleaner>();
RecurringJob.AddOrUpdate<Cleaner>("never-export", job => job.Run(), "0 1 * * *");
BackgroundJob.Enqueue(() => Mail.Send("never-export"));
''', 'Worker.java': '@Scheduled(cron = "0 0 * * * *")\npublic void sweep() {}',
        'cron.ts': 'cron.schedule("*/5 * * * *", refresh);',
        'maintenance.cron': '# daily job\n0 2 * * * /bin/cleanup --arg never-export'})
    rows = checks.analyze(roots, kinds=['jobs'])['items']
    assert {('BackgroundService', 'Poller'), ('Quartz', 'Cleaner'), ('Hangfire', 'Cleaner.Run'),
            ('Hangfire', 'Mail.Send'), ('scheduled', 'sweep'), ('cron', 'refresh'), ('cron', 'cleanup')} <= {
                (r['framework'], r['target']) for r in rows}
    assert 'never-export' not in json.dumps(rows)
    assert next(r for r in rows if r['target'] == 'refresh')['schedule'] == '*/5 * * * *'


def test_sql_catalog_scopes_calls_and_projections_across_batches(tmp_path):
    roots = _project(tmp_path, {'migrations/db.sql': '''-- CREATE VIEW fake AS SELECT * FROM phantom;
CREATE OR ALTER PROC [dbo].[Save] AS
BEGIN
INSERT INTO dbo.dest(id, amount) SELECT id, total FROM dbo.src;
EXEC dbo.audit @note='EXEC never_export';
END
GO
CREATE TRIGGER changed ON dbo.dest AFTER UPDATE AS
BEGIN
UPDATE audit_log SET changed=1;
END
GO
CREATE VIEW amounts AS SELECT dbo.tax(total) AS tax FROM dbo.src;
''', 'math.sql': '''CREATE OR REPLACE FUNCTION dbo.tax(n decimal) RETURNS decimal AS $$
BEGIN
SELECT rate FROM rules;
END
$$ LANGUAGE plpgsql;''', 'client.py': 'db.run("exec dbo.Save @id = ?")'})
    rows = checks.analyze(roots, kinds=['sql', 'fields'])['items']
    links = {(r['source'], r['relation'], r['target'], r['line']) for r in rows}
    assert {('dbo.Save', 'defines', 'procedure', 2), ('dbo.Save', 'writes_table', 'dbo.dest', 4),
            ('dbo.src.total', 'projects', 'dbo.dest.amount', 4), ('dbo.Save', 'calls', 'dbo.audit', 5),
            ('changed', 'fires_on', 'dbo.dest', 8), ('changed', 'writes_table', 'audit_log', 10),
            ('amounts', 'reads_table', 'dbo.src', 13), ('amounts', 'calls', 'dbo.tax', 13),
            ('dbo.tax', 'reads_table', 'rules', 3), ('client.py', 'calls', 'dbo.Save', 1)} <= links
    assert not any(s in json.dumps(rows) for s in ('phantom', 'never_export', 'fake'))
    assert not any(r['source'] == 'changed' and r['target'] == 'dbo.src' for r in rows)


def test_controller_rule_path_rules_and_diagram_drift(tmp_path):
    roots = _project(tmp_path, {'Api/CheckoutController.cs': '''class CheckoutController {
    CheckoutController(AppDbContext db, BillingService billing) {}
}
''', 'Core/BillingService.cs': 'class BillingService {}',
        'docs/Architecture.md': '''A paragraph: CheckoutController --> NotCode
```mermaid
flowchart TD
A[CheckoutController] --> RetiredService
A --> DB[(database)]
```
''', 'other.mmd': 'CheckoutController --> BillingService'})
    rows = checks.analyze(roots, kinds=['boundaries', 'diagrams'], diagrams=['docs/*.md'])['items']
    assert {(r['file'], r['line'], r['relation'], r['target']) for r in rows} == {
        ('Api/CheckoutController.cs', 2, 'forbidden_dependency', 'AppDbContext'),
        ('Api/CheckoutController.cs', 2, 'undocumented', 'BillingService'),
        ('docs/Architecture.md', 4, 'not_observed', 'RetiredService')}
    rule = [{'name': 'api-core', 'from': '**/Api/*', 'to': 'Core/*'}]
    violations = checks.analyze(roots, kinds=['boundaries'], rules=rule)['items']
    assert [(r['rule'], r['target_file']) for r in violations] == [('api-core', 'Core/BillingService.cs')]


def test_import_changes_compared_only_with_documented_sources(tmp_path):
    roots = _project(tmp_path, {'ui.ts': 'import {save} from "./api";\nimport "./log";',
                               'api.ts': 'import "./log";', 'log.ts': '', 'map.puml': 'ui --> api\nui --> old'})
    page = checks.analyze(roots, kinds=['diagrams'], limit=1)
    assert page['next_offset'] == 1 and page['total'] == 2
    second = checks.analyze(roots, kinds=['diagrams'], limit=1, offset=1)
    assert second['next_offset'] is None
    assert {(r['source'], r['relation'], r['target']) for r in page['items'] + second['items']} == {
        ('ui', 'not_observed', 'old'), ('ui', 'undocumented', 'log')}


def test_no_out_of_scope_reads_or_arbitrary_diagram_paths(tmp_path):
    root = tmp_path / 'repo'
    roots = _project(root, {'.graphifyignore': 'ignored/\n', 'ignored/skip.ts': 'process.env.HIDDEN',
                            'secrets/store.ts': 'process.env.HIDDEN', 'src/main.ts': 'process.env.PUBLIC'})
    (tmp_path / 'other.ts').write_text('process.env.HIDDEN')
    (root / 'link.ts').symlink_to(tmp_path / 'other.ts')
    (root / 'outside').symlink_to(tmp_path, target_is_directory=True)
    assert [r['target'] for r in checks.analyze(roots)['items']] == ['PUBLIC']
    with pytest.raises(ValueError):
        checks.analyze(roots, diagrams=['../*.md'])
    with pytest.raises(ValueError):
        checks.analyze(roots, rules=[{'name': 'bad', 'from': 'db'}])
