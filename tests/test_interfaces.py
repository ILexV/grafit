import argparse
import json
import os

import pytest

from grafit import interfaces


def test_dynamic_paths_are_diagnostic_not_missing_or_guessed_routes(tmp_path):
    (tmp_path / 'client.ts').write_text('''const BASE = "/maintenance";
type Action = "vacuum" | "compact";
function run(action: Action) { api.post(`${BASE}/${action}`, data); }
api.post(`${scopePath(id)}/preview`, data);
api.delete(`${scopePath(id)}/${item}`);
api.get(`/items/${id}`);
api.get("/missing");
api.post("/items/42", data);
function save(kind: Action) { api.put(`/items/${kind}/${id}/favorite`, data); }''')
    (tmp_path / 'server.ts').write_text('app.get("/items/:id", read); app.get("/maintenance/:id", read);'
                                        'app.put("/items/:kind/:id/favorite", save);')
    roots = {'app': tmp_path}
    report = interfaces.audit(roots)
    assert report['summary'] == {'http_unresolved_path': 3, 'http_missing_provider': 1, 'http_method_mismatch': 1}
    rows = interfaces.audit(roots, kinds=['http_unresolved_path'])['findings']
    assert [row['source']['line'] for row in rows] == [3, 4, 5]
    assert all(row['reason'] == 'Путь не вычислен' for row in rows)
    assert 'scopePath' not in str(rows)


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


def test_axios_routes_are_matched_before_reporting_missing_or_wrong_method(tmp_path):
    (tmp_path / 'client.ts').write_text('export const api = axios.create({baseURL: "/api"});')
    (tmp_path / 'access-hub.ts').write_text('import {api} from "./client";\n'
                                           'api.get("/v1/access-hub/status");\n'
                                           'api.post("/v1/access-hub/status");\n'
                                           'fetch("/v1/access-hub/status");')
    (tmp_path / 'AccessHubController.cs').write_text('[Route("api/v{version:apiVersion}/access-hub")]\n'
                                                    'class AccessHubController { [HttpGet("status")] }')
    rows = interfaces.audit({'app': tmp_path})['findings']
    assert [(r['source']['line'], r['path'], r['kind']) for r in rows] == [
        (3, '/api/v1/access-hub/status', 'http_method_mismatch'),
        (4, '/v1/access-hub/status', 'http_missing_provider')]


def test_audit_pages_filter_before_counting_and_require_cross_project_evidence(tmp_path, capsys):
    roots = {name: tmp_path / name for name in ('api', 'client')}
    for directory in roots.values():
        directory.mkdir()
    (roots['api'] / 'server.ts').write_text('app.post("/remote", save);')
    (roots['client'] / 'ui.ts').write_text('app.post("/local", save);\n'
                                          'fetch("/local");\nfetch("/missing");\n'
                                          'fetch("/remote");\nfetch("/remote");')
    all_rows = interfaces.audit(roots)
    assert all_rows['summary'] == {'http_method_mismatch': 3, 'http_missing_provider': 1}
    filters = dict(kinds=['http_method_mismatch'], cross_project_only=True, limit=1)
    first = interfaces.audit(roots, **filters)
    assert first['total'] == 2 and first['summary'] == {'http_method_mismatch': 2}
    assert first['next_offset'] == 1 and first['truncated']
    assert first['findings'][0]['source']['line'] == 4
    assert not interfaces.audit(roots, offset=2, **filters)['findings']
    assert interfaces.audit(roots, cross_project_only=True)['total'] == 2
    parser = argparse.ArgumentParser()
    interfaces.register(parser.add_subparsers())
    args = parser.parse_args(['interfaces', *map(str, roots.values()), '--kind', 'http_method_mismatch',
                              '--cross-project-only', '--offset', '1', '--limit', '1'])
    args.fn(args)
    last = json.loads(capsys.readouterr().out)
    assert last['findings'][0]['source']['line'] == 5
    assert last['next_offset'] is None and not last['truncated'] and last['summary'] == first['summary']
    with pytest.raises(ValueError):
        interfaces.audit(roots, offset=-1)
    with pytest.raises(ValueError):
        interfaces.audit(roots, kinds=['unknown'])


def test_partial_explains_failed_layers_without_returning_contents(tmp_path):
    (tmp_path / 'broken.ts').write_text('function unfinished() {')
    (tmp_path / 'binary.ts').write_bytes(b'\0hidden')
    (tmp_path / 'appsettings.json').write_text('{"ApiUrl":"hidden"')
    (tmp_path / 'ui.ts').write_text('fetch("/missing");')
    result = interfaces.audit({'app': tmp_path})
    assert result['partial'] == ['app']
    assert result['partial_reasons']['app'] == [
        {'code': 'invalid_appsettings'},
        {'code': 'unbalanced_delimiters', 'count': 1, 'files': ['broken.ts']},
        {'code': 'unreadable_source', 'count': 1, 'files': ['binary.ts']}]
    assert result['total'] == 1 and 'hidden' not in str(result)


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


def test_shell_helpers_are_scoped_to_matching_scripts_and_unambiguous_moves(tmp_path):
    roots = {name: tmp_path / name for name in ('a', 'b')}
    for project, root in roots.items():
        (root / 'scripts').mkdir(parents=True)
        (root / project).mkdir()
        body = f'cleanup() {{ echo {project}; }}\nfail() {{ exit {1 if project == "a" else 2}; }}\n'
        (root / f'unrelated-{project}.sh').write_text(body)
        (root / 'staging.sh').write_text('cleanup() { echo identical; }\n')
        (root / 'scripts/staging.sh').write_text(body)
        (root / project / 'moved.sh').write_text(body)
        (root / 'aaa.sh').write_text(body)
        (root / 'provision-realm.sh').write_text(body)
    rows = interfaces.audit(roots, kinds=['bash_function_drift'])['findings']
    assert [(r['source']['file'], r['target']['file'], r['name']) for r in rows] == [
        (left, right, name)
        for left, right in [('provision-realm.sh', 'provision-realm.sh'),
                            ('scripts/staging.sh', 'scripts/staging.sh'),
                            ('aaa.sh', 'aaa.sh'), ('a/moved.sh', 'b/moved.sh')]
        for name in ('cleanup', 'fail')]
    (roots['a'] / 'moved.sh').write_text('cleanup() { exit 4; }\n')
    assert not any('moved.sh' in row['source']['file'] for row in interfaces.audit(roots)['findings'])


def test_shell_pairs_are_not_limited_to_the_first_project(tmp_path):
    roots = {name: tmp_path / name for name in ('a', 'b', 'c')}
    for project, root in roots.items():
        root.mkdir()
        (root / 'staging.sh').write_text(f'check() {{ echo {project}; }}\n')
    rows = interfaces.audit(roots, kinds=['bash_script_drift'])['findings']
    assert [(r['source']['project'], r['target']['project']) for r in rows] == [
        ('a', 'b'), ('a', 'c'), ('b', 'c')]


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
