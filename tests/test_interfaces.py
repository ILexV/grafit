import json
import os

from grafit import interfaces


def test_http_method_and_missing(tmp_path):
    a, b = tmp_path / 'api', tmp_path / 'client'
    a.mkdir()
    b.mkdir()
    (a / 'Program.cs').write_text('var api = app.MapGroup("/api"); var g = api.MapGroup("/items");\n'
                                 'g.MapGet("/{id:int}", GetItem);')
    (b / 'Client.cs').write_text('client.GetAsync($"{baseUrl}/api/items/{id}");\n'
                                 'client.PostAsync("http://localhost:8081/api/items/12?token=hidden", data);\n'
                                 'client.GetStringAsync("/api/missing");')
    rows = interfaces.audit({'api': a, 'client': b})['findings']
    assert [r['kind'] for r in rows] == ['http_method_mismatch', 'http_missing_provider']
    assert rows[0]['providers'][0]['project'] == 'api'
    assert rows[0]['providers'][0]['method'] == 'GET'
    assert 'hidden' not in str(rows)


def test_declared_ports_and_named_authority(tmp_path):
    roots = {'catalog': tmp_path / 'catalog', 'idm': tmp_path / 'idm'}
    for root in roots.values():
        root.mkdir()
    (roots['catalog'] / 'Program.cs').write_text('app.MapGet("/products", Products);\n'
                                               'app.Run("http://catalog:8081");')
    (roots['idm'] / 'compose.yml').write_text('services:\n  idm:\n    ports:\n      - "9080:8080"\n')
    (roots['idm'] / 'client.ts').write_text('const BASE = "http://catalog:8080";\n'
                                           'fetch(`${BASE}/products`);\n'
                                           'fetch("http://catalog:8081/products");\n'
                                           'fetch("http://unrelated:8080/products");\n'
                                           'fetch("http://idm:8080/products");\n'
                                           'fetch("/products");')
    rows = interfaces.audit(roots)['findings']
    assert [(r['kind'], r['source']['line']) for r in rows] == [
        ('http_port_mismatch', 2), ('http_authority_mismatch', 5)]
    assert rows[0]['bindings'] == [{'project': 'catalog', 'file': 'Program.cs', 'line': 2, 'port': 8081}]
    assert 'unrelated' not in str(rows)


def test_wildcard_binding_does_not_invent_dns_names(tmp_path):
    (tmp_path / 'api.cs').write_text('app.MapGet("/items", Handler); app.Run("http://*:8081");')
    (tmp_path / 'client.ts').write_text('fetch("http://localhost:8080/items");\n'
                                       'fetch("http://catalog:8080/items");')
    rows = interfaces.audit({'catalog': tmp_path})['findings']
    assert [(r['source']['line'], r['bindings'][0]['port']) for r in rows] == [(1, 8081)]


def test_compose_distinguishes_internal_and_published_ports(tmp_path):
    (tmp_path / 'api.cs').write_text('app.MapGet("/items", GetItems);')
    (tmp_path / 'compose.yaml').write_text('services:\n  catalog:\n    ports: ["8081:80"]\n')
    (tmp_path / 'client.ts').write_text('fetch("http://catalog:80/items");\n'
                                       'fetch("http://localhost:8081/items");\n'
                                       'fetch("http://catalog:8081/items");')
    rows = interfaces.audit({'catalog': tmp_path})['findings']
    assert [(r['source']['line'], r['bindings'][0]['port']) for r in rows] == [(3, 80)]


def test_config_names_and_private_files(tmp_path, monkeypatch):
    (tmp_path / 'appsettings.json').write_text('{"Integration":{"ApiUrl":"hidden", "Timeout":2,}}')
    (tmp_path / 'compose.yml').write_text('services:\n  app:\n    environment:\n      Integration__ApiUrl: ${API_URL}\n      - Integration__TimeOut=2\n')
    (tmp_path / '_env.prod.example').write_text('API_URL=hidden\nIntegration__Timout=hidden')
    (tmp_path / 'install.sh').write_text('require_env API_URL\n: "${Integration__Timeout:?}"')
    for name in ('.env.example', '.env.sh', 'credentials.sh', 'secret.example', '_env.secret.example'):
        (tmp_path / name).touch()
    (tmp_path / 'deploy.sh').symlink_to(tmp_path / '.env.sh')
    opened = []
    original = os.open
    def observe(name, *args, **kwargs):
        opened.append(str(name))
        return original(name, *args, **kwargs)
    monkeypatch.setattr(os, 'open', observe)
    rows = interfaces.audit({'demo': tmp_path})['findings']
    assert not set(opened) & {'.env.example', '.env.sh', 'credentials.sh', 'secret.example', '_env.secret.example', 'deploy.sh'}
    assert [(r['kind'], r['key']) for r in rows] == [('config_missing_key', 'Integration:Timeout'),
                                                   ('config_unknown_key', 'Integration__Timout')]
    assert 'hidden' not in json.dumps(rows)


def test_delivery_drift(tmp_path):
    roots = {}
    for project, flag in [('a', '-e'), ('b', '-f')]:
        path = roots[project] = tmp_path / project
        path.mkdir()
        (path / 'provision-realm.sh').write_text(f'# {project}\ncheck() {{\n  test {flag} hidden\n}}\n')
    result = interfaces.audit(roots)
    assert {r['kind'] for r in result['findings']} == {'bash_function_drift', 'bash_script_drift'}
    assert all(r['target']['line'] == 3 for r in result['findings'])
    assert 'hidden' not in str(result)
    assert interfaces.audit(roots, limit=1)['truncated']
    (roots['b'] / 'provision-realm.sh').write_text('# updated\ncheck() {\n  test -e hidden\n}\n')
    assert not interfaces.audit(roots)['findings']
