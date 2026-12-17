import os

from grafit.contracts import links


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
