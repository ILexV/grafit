import os

from grafit.contracts import _extract, _index, links


def _put(root, name, source):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def test_http_links_scoped_typed_calls_with_method_and_parameter_normalization(tmp_path):
    ui, api = tmp_path / "ui", tmp_path / "api"
    _put(ui, "src/client.ts", """const BASE = '/api';
// fetch('/api/orders/42')
const sample = "fetch('/api/orders/42')";
authFetch(`${BASE}/orders/${encodeURIComponent(id)}?token=private`, {
    headers: {method: 'GET'}, method: 'PATCH'
});
axios.get<OrderDto>('https://example.org/api/orders/42/#top');
fetch('/api/orders/42', { method: selectedMethod });
""")
    _put(api, "orders.ts", """/* router.get('/api/orders/:id', commented); */
router.patch('/api/orders/:order', update);
router.get('/api/orders/:order', show);
router.delete('/api/orders/:order', remove);
router.get('/api/orders/:order/items', items);
""")
    assert not links({"ui": ui})
    roots = {"ui": ui, "orders": api}
    rows = links(roots)
    assert {(r["contract"], r["source"]["line"], r["target"]["line"]) for r in rows} == {
        ("PATCH /api/orders/{order}", 4, 2), ("GET /api/orders/{order}", 7, 3)}
    assert all(r["source"]["project"] == "ui" and r["target"]["project"] == "orders" for r in rows)
    assert "private" not in str(rows) and "example.org" not in str(rows)
    assert links(roots, "PATCH /API/ORDERS") == [r for r in rows if r["source"]["line"] == 4]
    assert links(roots, "/api/orders/:id") == rows
    assert links(roots, "src/client.ts") == rows
    assert not links(roots, "missing")


def test_jsx_interval_text_is_not_syntax_but_embedded_expressions_are():
    view = '''const row = <><td className="period">[{fmt(start)}, {fmt(end)})</td>
        <td>{items.map(i => <span>({i}</span>)}</td>
        <button onClick={() => fetch("/save")}>Save)</button></>;'''
    sites = _extract("History.tsx", view)
    assert [(s.role, s.name, s.line) for s in sites] == [('call', '/save', 3)]
    assert any(s.role == 'invalid' for s in _extract('History.tsx', view.replace('fmt(end)', 'fmt(end')))


def test_browser_lock_requests_are_not_http_calls():
    sites = _extract("locks.ts", '''
        navigator.locks.request("session.refresh", refresh);
        navigator.wakeLock.request("screen");
        const api: WakeLock | undefined = navigator.wakeLock;
        api!.request("screen");
        wakeLock?.request("screen");
        client.request("/other");
        request("/session");
        axios.request({url: "/save", method: "PUT"});
    ''')
    assert [(s.method, s.name) for s in sites if s.role == 'call'] == [
        ('GET', '/other'), ('GET', '/session'), ('PUT', '/save')]


def test_regex_literals_are_not_code_and_division_keeps_real_calls():
    sites = _extract("view.tsx", r'''fetch("/before");
const name = /filename\*=UTF-8''([^;\s]+)/i.exec(header);
const quoted = /* RFC */ /filename="?([^";]+)"?/i;
const text = input.replace(/{([^}]+)}/g, format);
const match = () => /[)}\/]/.test(input);
function ignore() { return /fetch('ignored')|GhostDto|[}/]/gi; }
const component = <div>{total / fetch("/divider") / scale}</div>;
fetch(`/after/${id}`, { method: 'PATCH' });''')
    assert [(s.role, s.method, s.name, s.line) for s in sites] == [
        ("call", "GET", "/before", 1), ("call", "GET", "/divider", 7),
        ("call", "PATCH", "/after/{param}", 8)]


def test_csharp_raw_verbatim_and_interpolated_literals_keep_real_contracts():
    sites = _extract("Data.cs", r'''var csv = $"\"{value.Replace("\"", "\"\"")}\"";
var prompt = """
    text ) } "create"
    client.GetAsync("/fake");
    """ + "\n" + $$""""literal """ {"""";
var example = @"line (
  app.MapGet(""/fake"", Handler);";
client.GetAsync($"/files/{id}");
app.MapGet("""/files/{id}""", Handler);''')
    assert [(s.role, s.name, s.line) for s in sites] == [
        ("call", "/files/{id}", 8), ("route", "/files/{id}", 9)]


def test_literals_do_not_hide_unbalanced_delimiters():
    for rel, source in [
        ("broken.ts", "const r = /[{]/;\nfunction broken() {"),
        ("broken.js", "const n = 1;\nn / (fetch('/a') / n;"),
        ("broken.cs", 'var s = """(""";\nclient.GetAsync("/a"));'),
    ]:
        assert [s.line for s in _extract(rel, source) if s.role == "invalid"] == [2]


def test_http_target_metadata_keeps_local_and_remote_axios_calls_distinct(tmp_path):
    _put(tmp_path, "client.ts", 'export const api = axios.create({baseURL: "//example.org/api"});')
    _put(tmp_path, "calls.ts", '''import {api} from "./client";
api.get("/external");
api.post("/local", {baseURL: "https://wrong", list: [1, 2]}, {baseURL: "/app"});
api.get("/other", {baseURL: `${config.baseUrl}/alt`});
fetch("/local");
fetch(`${settings.endpoint}/remote`);
axios.post("/body", {baseURL: "https://wrong"});
api.get("https://example.org/direct");''')
    calls = sorted((s.line, s.name, s.absolute, s.owner) for s, _ in _index("ui", tmp_path).resolved_sources()
                   if s.role == "call")
    assert calls == [
        (2, "/api/external", True, "api"), (3, "/app/local", False, "api"),
        (4, "/alt/other", True, "api"), (5, "/local", False, ""), (6, "/remote", True, ""),
        (7, "/body", False, "axios"), (8, "/direct", True, "api")]


def test_single_tree_prefers_explicit_route_and_resolves_group_prefixes(tmp_path):
    _put(tmp_path, "client.ts", """fetch('/users/me');
fetch(`/users/${id}`);
fetch('/api/invoices/3');
fetch('/v2/ping', {method: 'POST'});
fetch('/users/' + id);
""")
    _put(tmp_path, "users.py", """router = APIRouter(prefix='/users')
@router.get('/{user_id}')
def find(user_id): pass
@router.get('/me')
def current(): pass
""")
    _put(tmp_path, "handlers.cs", """[Route("api/invoices")]
public class InvoicesController {
    [HttpGet("{id:int}")]
    public void Get(int id) {}
}
var group = app.MapGroup("/v2");
group.MapPost("/ping", Ping);
""")
    assert {(r["source"]["line"], r["contract"]) for r in links({"mono": tmp_path})} == {
        (1, "GET /users/me"), (2, "GET /users/{user_id}"),
        (3, "GET /api/invoices/{id}"), (4, "POST /v2/ping"), (5, "GET /users/{user_id}")}


def test_axios_instance_is_scoped_to_module_and_resolves_versioned_routes(tmp_path):
    _put(tmp_path, "api/client.ts", """const BASE = "/api/";
export const api = axios.create({ headers: { baseURL: "/wrong" }, baseURL: BASE });
""")
    _put(tmp_path, "api/access.ts", """import { api as employee } from "./client";
employee.get<Blob>(`/v1/access-hub/events/${encodeURIComponent(id)}/picture`);
employee.get("/v2/access-hub/status");
employee.get("/v1/access-hub/status");
employee.get("/other/access-hub/status");
employee.get("/v1/users");
employee.request({ method: "POST", url: "/v1/access-hub" });
""")
    _put(tmp_path, "other/client.ts", 'export const api = axios.create({ baseURL: "/internal" });')
    _put(tmp_path, "other/client-use.ts", """import { api } from "./client";
api.get("/v1/access-hub/status");
api.get("https://outside.example/api/v1/access-hub/status?key=hidden");
fetch("/v1/access-hub/status");
api.get("/v1/access-hub/status", {baseURL: "/api"});
""")
    _put(tmp_path, "AccessController.cs", """[ApiVersion("1.0")]
[Route("api/v{version:apiVersion}/access-hub")]
public class AccessController {
  [HttpGet("events/{id:guid}/picture")] public void Picture() {}
  [HttpGet("status")] public void Status() {}
  [HttpPost] public void Save() {}
}
[ApiVersion("2.0")]
[Route("api/v{version:apiVersion}/different")]
public class NextController { [HttpGet("status")] public void Status() {} }
""")
    _put(tmp_path, "UsersController.cs", """[Route("api/v{version:apiVersion}/[controller]")]
public class UsersController { [HttpGet] public void List() {} }
""")
    roots = {"app": tmp_path}
    rows = links(roots, "/api/v1")
    assert {(r["source"]["file"], r["source"]["line"], r["target"]["line"]) for r in rows} == {
        ("api/access.ts", 2, 4), ("api/access.ts", 4, 5), ("api/access.ts", 6, 2),
        ("api/access.ts", 7, 6), ("other/client-use.ts", 3, 5), ("other/client-use.ts", 5, 5)}
    assert "hidden" not in str(rows)
    _put(tmp_path, "api/client.ts", 'export const api = axios.create({ baseURL: "/new" });')
    assert [(r["source"]["file"], r["source"]["line"]) for r in links(roots, "/api/v1")] == [
        ("other/client-use.ts", 3), ("other/client-use.ts", 5)]


def test_constant_dispatcher_exposes_only_checked_routes_and_real_clients(tmp_path):
    _put(tmp_path, "provider/Handler.cs", """class Handler {
  public const string RoutePrefix = "/api/v1/integration/idm/employees";
  public const string SearchPath = RoutePrefix + "/search";
  public const string SnapshotPath = RoutePrefix + "/snapshot";
  public const string ChangesPath = RoutePrefix + "/changes";
  public const string Unused = RoutePrefix + "/never";
  public static (Endpoint, Guid?)? Match(string method, string path) {
    var isPost = string.Equals(method, HttpMethods.Post, StringComparison.Ordinal);
    if (isPost && string.Equals(path, SearchPath, StringComparison.Ordinal)) { return (Search, null); }
    if (isPost && string.Equals(path, SnapshotPath, StringComparison.Ordinal)) { return (Snapshot, null); }
    if (!string.Equals(method, HttpMethods.Get, StringComparison.Ordinal)) { return null; }
    if (string.Equals(path, ChangesPath, StringComparison.Ordinal)) { return (Changes, null); }
    if (path.Length == RoutePrefix.Length + 1 + 36
        && path.StartsWith(RoutePrefix + "/", StringComparison.Ordinal)
        && IsLowercaseGuid(path.AsSpan(RoutePrefix.Length + 1))) { return (Card, id); }
    return null;
  }
}""")
    roots = {"hr": tmp_path / "provider"}
    assert not links(roots)
    query = "integration/idm/employees"
    rows = links(roots, query)
    prefix = "/api/v1/" + query
    assert {(row["contract"], row["target"]["line"]) for row in rows} == {
        ("POST " + prefix + "/search", 9), ("POST " + prefix + "/snapshot", 10),
        ("GET " + prefix + "/changes", 12), ("GET " + prefix + "/{id:guid}", 13)}
    assert all(row["kind"] == "provider" and row["source"] is None for row in rows)
    _put(tmp_path, "consumer/Client.cs", """const string Prefix = "/api/v1/integration/idm/employees";
const string Search = Prefix + "/search";
client.PostAsJsonAsync(Search, filter);
client.GetAsync(Search);
client.PostAsync(Prefix + "/snapshot", data);
new HttpRequestMessage(HttpMethod.Get, Prefix + "/changes?since=hidden");
client.GetFromJsonAsync<Card>($"{Prefix}/{employeeId:D}");
""")
    roots["idm"] = tmp_path / "consumer"
    rows = links(roots, query)
    assert {(row["source"]["line"], row["target"]["line"]) for row in rows} == {
        (3, 9), (5, 10), (6, 12), (7, 13)}
    assert "hidden" not in str(rows)


def test_constant_mapgroup_and_aspnet_absolute_action(tmp_path):
    _put(tmp_path, "Program.cs", """const string Root = "/api";
const string Status = "/status";
var group = app.MapGroup(Root);
group.MapGet(Status, StatusHandler);
app.MapHealthChecks("/health");
[Route("api/ignored")]
class RecordsController { [HttpPost("/api/v{version:apiVersion}/records")] public void Post() {} }
""")
    _put(tmp_path, "client.ts", """fetch("/api/status");
fetch("/health");
fetch("/api/v2/records", {method: "POST"});
fetch("/api/vbogus/records", {method: "POST"});
""")
    assert {(r["source"]["line"], r["target"]["line"]) for r in links({"app": tmp_path})} == {
        (1, 4), (2, 5), (3, 7)}


def test_ws_fanout_and_envelopes_are_directional_and_case_sensitive(tmp_path):
    ui, api = tmp_path / "ui", tmp_path / "api"
    _put(api, "push.ts", """io.emit('order:created', item);
socket.send(JSON.stringify({ type: 'board_changed', board }));
// socket.emit('comment', message)
""")
    _put(ui, "events.ts", """socket.on('order:created', added);
socket.once('order:created', animate);
if (msg.type === 'board_changed') redraw();
socket.on('comment', noop);
socket.on('Order:Created', wrongCase);
switch (msg.type) { case 'board_changed': render(); break; }
""")
    roots = {"ui": ui, "api": api}
    rows = links(roots, "ws")
    assert {(r["contract"], r["source"]["line"], r["target"]["line"]) for r in rows} == {
        ("order:created", 1, 1), ("order:created", 1, 2), ("board_changed", 2, 3), ("board_changed", 2, 6)}
    assert all(r["source"]["project"] == "api" and r["target"]["project"] == "ui" for r in rows)


def test_dto_consumer_to_declaration_in_selected_projects_only(tmp_path):
    _put(tmp_path, "models/Order.cs", "public record OrderDto(int Id);")
    _put(tmp_path, "models/shared/types.ts", "export interface AgentActivity { name: string }")
    _put(tmp_path, "other/Order.cs", "public record OrderDto(int Id);")
    _put(tmp_path, "shop/detail.ts", """import type { AgentActivity } from '@org/shared';
function show(order: OrderDto, agent: AgentActivity): OrderDto { return order; }
""")
    roots = {k: tmp_path / k for k in ["shop", "models"]}
    rows = links(roots)
    assert [(r["contract"], r["source"]["line"], r["target"]["file"]) for r in rows] == [
        ("AgentActivity", 1, "shared/types.ts"), ("OrderDto", 2, "Order.cs")]
    more = links({**roots, "other": tmp_path / "other"}, "OrderDto")
    assert {r["target"]["project"] for r in more} == {"other", "models"}
    assert all(r["confidence"] < rows[1]["confidence"] for r in more)
    assert links(roots) == rows


def test_mirrored_type_is_weaker_evidence_than_direct_use(tmp_path):
    _put(tmp_path, "client/types.ts", "export interface InvoiceDto { id: number }")
    _put(tmp_path, "server/Invoice.cs", "public record InvoiceDto(int Id);")
    _put(tmp_path, "client/list.ts", "function draw(item: InvoiceDto) {}")
    rows = links({"app": tmp_path}, "InvoiceDto")
    mirror, = [r for r in rows if r["source"]["file"] == "client/types.ts"]
    assert mirror["target"]["file"] == "server/Invoice.cs"
    assert mirror["confidence"] < next(r["confidence"] for r in rows if r["source"]["file"] == "client/list.ts")


def test_change_replacement_and_deletion_are_visible_without_restart(tmp_path):
    roots = {"app": tmp_path}
    _put(tmp_path, "caller.ts", "fetch('/a'); fetch('/b');")
    route = _put(tmp_path, "handler.ts", "app.get('/a', h)")
    first = links(roots)
    assert first[0]["contract"] == "GET /a"
    first[0]["source"]["line"] = 99
    assert links(roots)[0]["source"]["line"] == 1
    changed = _put(tmp_path, "new.ts", "app.get('/b', h)")
    old = route.stat()
    os.utime(changed, ns=(old.st_atime_ns, old.st_mtime_ns))
    changed.replace(route)
    assert [r["contract"] for r in links(roots)] == ["GET /b"]
    route.unlink()
    assert not links(roots)


def test_no_links_from_sensitive_ignored_linked_or_unselected_sources(tmp_path):
    root = tmp_path / "selected"
    _put(root, "caller.js", "fetch('/hidden')")
    _put(root, ".graphifyignore", "generated/\n")
    source = "app.get('/hidden', h)"
    for name in (".env.local.js", "secrets.ts", "credentials.js", "secrets/a.ts", "server/data/db.ts",
                 "generated/old.ts", "node_modules/x/api.ts", "tests/demo.ts", ".git/route.ts"):
        _put(root, name, source)
    _put(root, "nested/.git/HEAD", "")
    _put(root, "nested/app.ts", source)
    outside = _put(tmp_path, "other/app.ts", source)
    (root / "linked.ts").symlink_to(outside)
    (root / "hardlink.ts").hardlink_to(_put(tmp_path, "hidden.ts", source))
    (root / "linked-folder").symlink_to(outside.parent, target_is_directory=True)
    (tmp_path / "alias").symlink_to(outside.parent, target_is_directory=True)
    assert not links({"app": root, "alias": tmp_path / "alias"})
    assert not links({})
