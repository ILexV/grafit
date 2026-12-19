import json

import pytest

from grafit import interfaces


def test_exclusions_apply_only_to_missing_calls_in_the_configured_source_project(tmp_path):
    roots = {name: tmp_path / name for name in ('a', 'b')}
    for root in roots.values():
        root.mkdir()
        (root / 'AccessHubClient.cs').write_text('client.GetAsync("/remote");')
    root = roots['a']
    (root / 'vendor.ts').write_text('externalClient.get("/invoice");\n'
                                    'fetch("/details?q=private");\nfetch("/details", {method:"POST"});\n'
                                    'api.put("/api/v1/me", data);\nfetch("/third");')
    (root / 'other.ts').write_text('fetch("/details"); app.get("/api/v1/me", me);')
    (root / '.grafit').mkdir()
    config = root / '.grafit/interfaces.json'
    config.write_text(json.dumps({'http_exclude': [
        {'client': 'AccessHubClient'}, {'client': 'externalClient'},
        {'file': 'vendor.ts', 'path': '/details', 'method': 'GET'}, {'path': '/third'},
        {'path': '/api/v1/me'}]}))
    result = interfaces.audit(roots)
    assert not result['partial'] and 'private' not in str(result)
    assert result['summary'] == {'http_missing_provider': 3, 'http_method_mismatch': 1}
    assert [(r['source']['project'], r['path'], r['method']) for r in result['findings']] == [
        ('a', '/details', 'GET'), ('a', '/details', 'POST'), ('a', '/api/v1/me', 'PUT'), ('b', '/remote', 'GET')]
    config.write_text('{"http_exclude":[]}')
    assert interfaces.audit(roots)['summary']['http_missing_provider'] == 7


@pytest.mark.parametrize('bad', ['directory_link', 'file_link', 'hard_link', 'oversize', 'invalid', 'duplicate'])
def test_unsafe_exclusions_fail_closed_without_leaking_values(tmp_path, bad):
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'client.ts').write_text('fetch("/external");')
    config = root / '.grafit/interfaces.json'
    source = tmp_path / 'interfaces.json'
    source.write_text('{"http_exclude":[{"path":"/external"}]}')
    if bad == 'directory_link':
        config.parent.symlink_to(tmp_path)
    else:
        config.parent.mkdir()
        if bad == 'file_link':
            config.symlink_to(source)
        elif bad == 'hard_link':
            config.hardlink_to(source)
        elif bad == 'oversize':
            config.write_text(' ' * 65536 + source.read_text())
        elif bad == 'duplicate':
            config.write_text('{"http_exclude":[{"path":"/hidden","path":"/external"}]}')
        else:
            config.write_text('{"http_exclude":[{"path":"/external"},{"clent":"hidden"}]}')
    result = interfaces.audit({'app': root})
    assert result['partial_reasons'] == {'app': [{'code': 'invalid_http_exclusions'}]}
    assert result['summary'] == {'http_missing_provider': 1} and 'hidden' not in str(result)
    assert not interfaces.audit({'app': root}, kinds=['bash_script_drift'])['partial']


def test_static_version_only_for_local_frontend_reads(tmp_path):
    (tmp_path / 'main.ts').write_text('fetch("/version.json?v=42");\nfetch("/version.json",{method:"HEAD"});\n'
                                     'fetch("/api/version.json");\nfetch("/version.json", {method:"POST"});\n'
                                     'fetch("https://vendor.invalid/version.json");\nfetch("/orders.json");')
    (tmp_path / 'Client.cs').write_text('client.GetAsync("/version.json");')
    rows = interfaces.audit({'app': tmp_path})['findings']
    assert [(r['source']['line'], r['method']) for r in rows] == [
        (1, 'GET'), (3, 'GET'), (4, 'POST'), (5, 'GET'), (6, 'GET')]
    assert all(r['reachability'] == 'unknown' for r in rows)
    (tmp_path / 'api.ts').write_text('app.post("/version.json", write);')
    assert interfaces.audit({'app': tmp_path})['summary']['http_method_mismatch'] == 4


def test_sibling_product_does_not_mask_same_origin_method_mismatch(tmp_path):
    local, other = tmp_path / 'local', tmp_path / 'other'
    local.mkdir()
    other.mkdir()
    (local / 'client.ts').write_text('export const api = axios.create({baseURL:"/api"});\n'
                                     'export const external = axios.create({baseURL:"https://remote.invalid/api"});')
    (local / 'me.ts').write_text('import {api, external} from "./client";\napi.put("/v1/me", data);\n'
                                 'external.put("/v1/me", data);\nfetch("https://other.invalid/api/v1/me",{method:"PUT"});\n'
                                 'api.put("/v1/shared", data);\napi.put("/users/me", data);')
    (local / 'MeController.cs').write_text('[Route("api/v{version:apiVersion}/me")]\n'
                                           'class MeController { [HttpGet] }\napp.MapGet("/api/users/{id}", Read);')
    (other / 'api.ts').write_text('app.put("/api/v1/me", save); app.put("/api/v1/shared", save); '
                                  'app.put("/api/users/me", save);')
    roots = {'local': local, 'other': other}
    row, = interfaces.audit(roots)['findings']
    assert row['kind'] == 'http_method_mismatch' and row['source']['line'] == 2
    assert [(p['project'], p['method']) for p in row['providers']] == [('local', 'GET')]
    assert not interfaces.audit(roots, cross_project_only=True)['findings']


def test_spa_actions_are_traced_by_export_and_page_not_shared_module_or_redirect(tmp_path):
    src = tmp_path / 'frontend/src'
    for folder in ('api', 'pages', 'routes'):
        (src / folder).mkdir(parents=True)
    (src / 'api/actions.ts').write_text('export async function block(id: string): Promise<void> {\n'
                                        '  await api.post(`/org/${id}/block`);\n}\n'
                                        'export const save = () => api.put("/me", data);\n'
                                        'export function unknown() { return fetch("/other"); }')
    (src / 'pages/DetailPage.tsx').write_text('import {block as close} from "@/api/actions";\n'
                                              'export default function Detail() { return close(id); }')
    (src / 'pages/ProfilePage.tsx').write_text('import {save, unknown} from "../api/actions";\n'
                                               'useMutation({ mutationFn: save }); // unknown()')
    router = src / 'routes/router.tsx'
    router.write_text('import Detail from "../pages/DetailPage";\ncreateBrowserRouter([\n'
                      ' {path:"/org/:id", element:<Navigate to="/" />}, // <Detail />\n'
                      ' {path:"/profile", lazy: lazyWithReload(() => import("@/pages/ProfilePage"))}\n]);\n'
                      'const unrelated = {element: <Detail />};')
    roots = {'app': tmp_path}
    block, profile, unknown = interfaces.audit(roots)['findings']
    assert block['reachability'] == 'no_route_found'
    assert block['route_evidence']['page']['file'] == 'frontend/src/pages/DetailPage.tsx'
    assert block['route_evidence']['router']['line'] == 2
    assert profile['reachability'] == 'routed' and profile['route_evidence']['router']['line'] == 4
    assert unknown['reachability'] == 'unknown' and 'route_evidence' not in unknown
    router.write_text('import Detail from "../pages/DetailPage";\n<Route path="/org/:id" element={<Detail />} />')
    assert interfaces.audit(roots)['findings'][0]['reachability'] == 'routed'
    router.write_text('const Detail = React.lazy(() => import("../pages/DetailPage"));\n'
                      'createBrowserRouter([{ path:"/org/:id", Component: Detail }]);')
    assert interfaces.audit(roots)['findings'][0]['reachability'] == 'routed'
    router.write_text('const router = createBrowserRouter(dynamicRoutes);')
    assert all(r['reachability'] == 'unknown' for r in interfaces.audit(roots)['findings'])
