"""Реальный Roslyn из SDK, временные проекты без сети, MSBuild и FalkorDB."""
import pytest

from grafit import roslyn


def _file(root, rel, text):
    path = root / rel
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text, encoding='utf-8')
    return {'id': rel, 'label': path.name, 'source_file': rel, 'file_type': 'code'}


@pytest.fixture
def compiler(tmp_path):
    if not roslyn._runtime(tmp_path):
        pytest.skip('Нужен доверенный .NET SDK 8 или новее')


def _relations(nodes, links):
    labels = {n['id']: n['label'] for n in nodes}
    return {(labels[e['source']], e['relation'], labels[e['target']]) for e in links}


def test_controller_to_request_handler_registered_repository_and_table(tmp_path, compiler):
    nodes = [_file(tmp_path, 'App.cs', '''using Microsoft.Extensions.DependencyInjection;
interface ISender { void Send(object command); }
interface IRequestHandler<T> { void Handle(T request); }
record CreateOrder(int Id);
class Controller(ISender bus) {
    public void Post() { var cmd = new CreateOrder(2); bus.Send(cmd); }
}
interface IStore { void Save(); }
class Handler(IStore store) : IRequestHandler<CreateOrder> {
    public void Handle(CreateOrder command) => store.Save();
}
class Other : IStore { public void Save() {} }
class SqlStore(ShopContext db) : IStore {
    public void Save() => db.Orders.Add(new Order());
}
class Program {
    void Start(IServiceCollection services) => services.AddScoped<IStore, SqlStore>();
}
'''), _file(tmp_path, 'Data.cs', '''class DbContext {}
class DbSet<T> { public void Add(T item) {} }
class ShopContext : DbContext { public DbSet<Order> Orders { get; set; } }
[Table("orders_v2")] class Order {}
class Init : Migration {
    protected override void Up(MigrationBuilder migrationBuilder) {
        migrationBuilder.CreateTable(name: "orders_v2", columns: table => new {});
    }
}
''')]
    links = []
    roslyn.augment(tmp_path, nodes, links)
    edges = _relations(nodes, links)
    assert ('Post()', 'mediatr_send', 'CreateOrder') in edges
    assert ('CreateOrder', 'mediatr_handler', 'Handle()') in edges
    assert ('Handler', 'references', 'IStore') in edges
    assert ('IStore', 'di_registers', 'SqlStore') in edges or ('IStore', 'di_registers_inferred', 'SqlStore') in edges
    calls = {(e['relation'], e['target']) for e in links if e['relation'].startswith('calls') and
             next(n for n in nodes if n['id'] == e['source'])['label'] == 'Handle()'}
    saves = {n['source_location']: n['id'] for n in nodes if n['label'] == 'Save()'}
    assert calls == {('calls_roslyn', saves['L8-L8']), ('calls_inferred', saves['L14-L14'])}
    assert ('Save()', 'ef_access', 'Orders') in edges
    assert ('ShopContext', 'ef_dbset', 'Orders') in edges
    assert ('Orders', 'ef_entity', 'Order') in edges
    assert ('Order', 'ef_table_inferred', 'Table orders_v2') in edges
    assert ('Up()', 'ef_migration_inferred', 'Table orders_v2') in edges
    assert not any(n['label'] == 'Table Orders' for n in nodes)


def test_unrestored_packages_and_scope_isolation(tmp_path, compiler, monkeypatch):
    marker = tmp_path / 'executed'
    _file(tmp_path, 'Core/Core.csproj', '<Project/>')
    _file(tmp_path, 'Unrelated/Other.csproj', '<Project/>')
    _file(tmp_path, 'Web/Web.csproj', f'''<Project Sdk="Microsoft.NET.Sdk">
<ItemGroup><ProjectReference Include="..\\Core\\Core.csproj"/></ItemGroup>
<Target Name="Build"><Exec Command="touch {marker}"/></Target></Project>''')
    nodes = [_file(tmp_path, 'Core/Feature.cs', '''namespace Feature;
public record GetOrders();
public class QueryHandler(Context db) : IRequestHandler<GetOrders, int> {
    public int Handle(GetOrders input, System.Threading.CancellationToken ct) => db.Items.Count();
}
public class Context : DbContext {
    public DbSet<Order> Items { get; set; }
    void Configure(ModelBuilder builder) => builder.Entity<Order>().ToTable("sales");
}
public class Order {}
public static class Actions {
    public static void Apply(string text) {}
    public static void Apply(int number) {}
}
'''), _file(tmp_path, 'Web/View.cs', f'''using Feature;
class View(IMediator sender) {{
    void Submit() {{ sender.Send(new GetOrders()); Actions.Apply(3); }}
    void Unknown(dynamic obj) {{ obj.Send(new GetOrders()); }}
    static void Main() => System.IO.File.WriteAllText(@"{marker}", "bad");
}}
'''), _file(tmp_path, 'Unrelated/Other.cs', '''namespace Feature;
public class GetOrders {}
public static class Actions { public static void Apply(int number) {} }
class Fake { void Send(GetOrders request) {} void Bad() => Send(new GetOrders()); }
''')]
    nodes += [{'id': 'submit', 'label': '.Submit()', 'source_file': 'Web/View.cs', 'source_location': 'L3'},
              {'id': 'overload', 'label': '.Apply()', 'source_file': 'Core/Feature.cs', 'source_location': 'L13'}]
    links = [{'source': 'submit', 'target': 'overload', 'relation': 'calls', 'weight': 0.9}]
    monkeypatch.setenv('DOTNET_STARTUP_HOOKS', str(tmp_path / 'bad.dll'))
    roslyn.augment(tmp_path, nodes, links)
    assert not marker.exists()
    assert links[0] == {'source': 'submit', 'target': 'overload', 'relation': 'calls_roslyn', 'weight': 0.9}
    edges = _relations(nodes, links)
    assert ('.Submit()', 'mediatr_send_inferred', 'GetOrders') in edges
    assert ('GetOrders', 'mediatr_handler_inferred', 'Handle()') in edges
    assert ('Handle()', 'ef_access', 'Items') in edges
    assert ('Items', 'ef_entity_inferred', 'Order') in edges
    assert ('Order', 'ef_table_inferred', 'Table sales') in edges
    assert not any(rel.startswith('mediatr_send') and label != '.Submit()' for label, rel, _ in edges)


def test_ignored_secrets_symlinks_and_outside_sources_are_not_analyzed(tmp_path, compiler):
    root = tmp_path / 'src'
    root.mkdir()
    _file(root, '.graphifyignore', 'ignored/\n')
    nodes = [_file(root, rel, 'class Hidden {}') for rel in
             ('ignored/X.cs', 'secrets/Y.cs', '../Outside.cs', 'obj/Generated.cs', 'server/data/S.cs')]
    (root / 'Alias.cs').symlink_to(tmp_path / 'Outside.cs')
    nodes.append({'id': 'alias', 'label': 'Alias.cs', 'source_file': 'Alias.cs'})
    _file(root, 'App.csproj', '<Project><ItemGroup><Compile Remove="Legacy/**/*.cs" /></ItemGroup></Project>')
    nodes.append(_file(root, 'Legacy/Removed.cs', 'class Hidden {}'))
    _file(root, 'Omitted.cs', 'class Hidden {}')
    nodes.append(_file(root, 'Main.cs', '''class Visible : DbContext {
    public DbSet<Item> Rows {get; set;}
    void Configure(ModelBuilder b) => b.Entity<Item>().ToTable("secret=value");
}
class Item {}
'''))
    links = []
    roslyn.augment(root, nodes, links)
    assert ('Item', 'ef_table_inferred', 'Table Rows') in _relations(nodes, links)
    assert not any(n.get('label') == 'Hidden' or 'secret=value' in n['id'] for n in nodes)


def test_untrusted_or_absent_sdk_preserves_graph(tmp_path, monkeypatch):
    nodes = [_file(tmp_path, 'A.cs', 'class A {}')]
    exe = tmp_path / 'dotnet'
    exe.write_text('#!/bin/sh\ntouch "$0.started"\n')
    exe.chmod(0o755)
    for path in (str(tmp_path), ''):
        monkeypatch.setenv('PATH', path)
        roslyn.augment(tmp_path, nodes, [])
    assert not (tmp_path / 'dotnet.started').exists()
    assert len(nodes) == 1
