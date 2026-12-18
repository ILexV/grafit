"""Проверка связей на маленьких проектах без graphify, БД и среды JavaScript."""
from pathlib import Path

from grafit import enrich, frontend_sql


def _files(root, sources):
    nodes = []
    for sf, text in sources.items():
        path = root / sf
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        nodes.append({'id': sf, 'source_file': sf, 'label': Path(sf).name, 'file_type': 'code'})
    return nodes


def _relations(nodes, links):
    labels = {n['id']: n['label'].rstrip('()') for n in nodes}
    return {(labels[e['source']], e['relation'], labels[e['target']]) for e in links}


def test_store_actions_aliases_hooks_and_selective_render(tmp_path):
    nodes = _files(tmp_path, {
        'state/cart.ts': '''import {create} from 'zustand';
export const useCartStore = create<Cart>()((set, get) => ({
  count: 0, currency: 'RUB',
  increment: () => set(s => ({count: s.count + 1})),
  switch: currency => set({currency}),
  reset: () => set({count: get().count - 1})
}));
export const selectCount = (s: Cart) => s.count;
''',
        'useTotal.ts': '''import { useCartStore as useLocal, selectCount } from './state/cart.js';
export function useTotal() { return useLocal(selectCount); }
''',
        'ui.tsx': '''import {useTotal} from './useTotal';
import {useCartStore} from './state/cart';
export const Counter = memo(() => <span>{useTotal()}</span>);
export function Money() {
  const currency = useCartStore(s => s.currency);
  return <b>{currency}</b>;
}
export function Panel() {
  const onClick = () => useCartStore.setState({count: 2});
  return <div onClick={onClick}><Counter/><Money/></div>;
}
export function Snapshot() { return <i>{useCartStore.getState().count}</i>; }
export function Logger() {
  useCartStore.subscribe(s => s.count, log);
  return <div/>;
}
''',
    })
    nodes.append({'id': 'money', 'label': 'Money()', 'source_file': 'ui.tsx', 'source_location': 'L4'})
    links = []
    frontend_sql.augment(tmp_path, nodes, links)
    rels = _relations(nodes, links)
    assert {('Panel', 'renders', 'Counter'), ('Panel', 'renders', 'Money'),
            ('Counter', 'uses_hook', 'useTotal'), ('useTotal', 'subscribes_to', 'useCartStore'),
            ('useTotal', 'selects_state', 'useCartStore.count'),
            ('useTotal', 'calls_inferred', 'selectCount'),
            ('selectCount', 'selects_state', 'useCartStore.count'),
            ('Money', 'reads_state', 'useCartStore.currency'),
            ('Snapshot', 'reads_state', 'useCartStore.count'),
            ('Logger', 'subscribes_to', 'useCartStore'),
            ('useCartStore.increment', 'writes_state', 'useCartStore.count'),
            ('useCartStore.increment', 'reads_state', 'useCartStore.count'),
            ('useCartStore.switch', 'writes_state', 'useCartStore.currency'),
            ('useCartStore.reset', 'reads_state', 'useCartStore.count'),
            ('Panel', 'writes_state', 'useCartStore.count')} <= rels
    assert {(a, b) for a, r, b in rels if r == 'may_rerender'} == {
        ('useCartStore.count', 'Counter'), ('useCartStore.currency', 'Money')}
    assert any(e['target'] == 'money' and e['relation'] == 'may_rerender' for e in links)
    assert ('Snapshot', 'subscribes_to', 'useCartStore') not in rels


def test_whole_store_local_state_shallow_selectors_and_immer(tmp_path):
    nodes = _files(tmp_path, {'ui.tsx': '''import {create} from 'zustand';
const useSettings = create(immer(set => ({
  theme: 'dark', locale: 'ru', user: {},
  toggle: () => set(s => { s.theme = 'light'; })
})));
function Avatar() {
  const [open, setOpen] = React.useState<boolean>(false);
  const {theme, user} = useSettings(useShallow(({theme,user}) => ({theme,user})));
  return <div onClick={() => setOpen(!open)}>{user.name}{theme}</div>;
}
function Full() { const {locale} = useSettings(); return <p>{locale}</p>; }
class App extends React.Component { render() { return <Full/>; } }
// useSettings.setState({ignored: true});
/* function Bogus() { return useSettings(s => s.fake); } */
const text = 'useSettings(s => s.missing)';
'''})
    links = []
    frontend_sql.augment(tmp_path, nodes, links)
    rels = _relations(nodes, links)
    assert {('useSettings.toggle', 'writes_state', 'useSettings.theme'),
            ('Avatar', 'writes_state', 'Avatar.open'), ('Avatar.open', 'may_rerender', 'Avatar'),
            ('useSettings.user', 'may_rerender', 'Avatar'), ('useSettings.theme', 'may_rerender', 'Avatar'),
            ('useSettings.locale', 'may_rerender', 'Full')} <= rels
    assert ('useSettings.locale', 'may_rerender', 'Avatar') not in rels
    assert ('Full', 'reads_state', 'useSettings.locale') in rels
    assert ('Full', 'selects_state', 'useSettings.locale') not in rels
    assert ('App', 'renders', 'Full') in rels
    assert not any(any(k in n['label'] for k in ('ignored', 'fake', 'missing', 'Bogus')) for n in nodes)


def test_duplicate_store_names_stay_separate(tmp_path):
    nodes = _files(tmp_path, {'a.ts': 'export const useStore = create(set => ({a: 1}));',
                              'b.ts': 'export const useStore = create(set => ({a: 2}));',
                              'ui.tsx': '''import {useStore as useA} from './a';
import {useStore as useB} from './b';
function Alpha() {return <p>{useA(s => s.a)}</p>}
function Beta() {return <p>{useB(s => s.a)}</p>}'''})
    links = []
    frontend_sql.augment(tmp_path, nodes, links)
    by_id = {n['id']: n for n in nodes}
    assert {(by_id[e['source']]['source_file'], by_id[e['target']]['label'])
            for e in links if e['relation'] == 'may_rerender'} == {('a.ts', 'Alpha'), ('b.ts', 'Beta')}


def test_sql_qualified_join_column_aliases_and_literals(tmp_path):
    nodes = _files(tmp_path, {'report.py': '''# "SELECT * FROM fake"
def report(db):
    return db.query("""SELECT c.id, c.name AS customer, SUM(o.total) amount
        FROM sales.customers c LEFT JOIN orders AS o ON o.customer_id = c.id
        WHERE c.city = 'New York' AND o.status = :status /* JOIN bogus */
        GROUP BY c.id, c.name""")
'''})
    nodes.append({'id': 'report', 'label': 'report()', 'source_file': 'report.py', 'source_location': 'L2-L6'})
    links = []
    enrich.augment(tmp_path, nodes, links)
    frontend_sql.augment(tmp_path, nodes, links)
    rels = _relations(nodes, links)
    for owner in ('report', 'SQL SELECT sales.customers'):
        assert {target for src, rel, target in rels if src == owner and rel == 'reads_table'} == {
            'sales.customers', 'orders'}
        assert {target for src, rel, target in rels if src == owner and rel == 'reads_column'} == {
            'sales.customers.id', 'sales.customers.name', 'sales.customers.city', 'orders.total',
            'orders.customer_id', 'orders.status'}
    assert 'New York' not in str(nodes)
    assert all(n['no_snippet'] for n in nodes if n['id'].startswith(('embedded:', 'sql:')))


def test_sql_dml_multiple_statements_standalone_and_embedded(tmp_path):
    nodes = _files(tmp_path, {'save.ts': '''// `UPDATE hidden SET id = 1`
export function save() {
  db.run(sql`UPDATE [dbo].[accounts] AS a SET balance = a.balance + ${delta}, updated = NOW()
             WHERE a.id = ${id}`);
  db.run(`DELETE FROM payments WHERE account_id = ?`);
}
'''})
    nodes.append({'id': 'save', 'label': 'save()', 'source_file': 'save.ts', 'source_location': 'L2-L6'})
    (tmp_path / 'archive.sql').write_text('''-- UPDATE hidden SET id = 1;
INSERT INTO archive (id, amount) SELECT p.id, p.total FROM payments p;
UPDATE payments SET archived = TRUE WHERE total > 0;
DELETE FROM archive WHERE id = :id AND note = 'DELETE FROM fake;';
''')
    links = []
    frontend_sql.augment(tmp_path, nodes, links, files=['archive.sql'])
    rels = _relations(nodes, links)
    assert {('save', 'writes_table', 'dbo.accounts'), ('save', 'writes_column', 'dbo.accounts.balance'),
            ('save', 'writes_column', 'dbo.accounts.updated'), ('save', 'reads_column', 'dbo.accounts.balance'),
            ('save', 'reads_column', 'dbo.accounts.id'), ('save', 'writes_table', 'payments'),
            ('save', 'reads_column', 'payments.account_id'), ('archive.sql', 'writes_table', 'archive'),
            ('archive.sql', 'writes_column', 'archive.amount'), ('archive.sql', 'reads_table', 'payments'),
            ('archive.sql', 'reads_column', 'payments.total'), ('archive.sql', 'writes_column', 'payments.archived'),
            ('archive.sql', 'reads_column', 'archive.id')} <= rels
    assert {n['label'] for n in nodes if n['id'].startswith('sql:column:')} == {
        'dbo.accounts.balance', 'dbo.accounts.id', 'dbo.accounts.updated', 'payments.account_id',
        'archive.id', 'archive.amount', 'archive.note', 'payments.id', 'payments.total', 'payments.archived'}
    assert 'fake' not in str(nodes) and 'hidden' not in str(nodes)
    before = len(nodes), len(links)
    frontend_sql.augment(tmp_path, nodes, links, files=['archive.sql'])
    assert before == (len(nodes), len(links))


def test_rejects_unsafe_paths_secret_values_and_dynamic_tables(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    (root / '.graphifyignore').write_text('private/\n')
    nodes = _files(root, {sf: 'SELECT * FROM hidden;' for sf in (
        'private/skip.sql', 'server/data/unsafe.sql', 'secrets/secret.sql', '../outside.sql')})
    nodes += _files(root, {'ok.ts': '''const q = `SELECT * FROM ${table}`;
const q2 = "UPDATE auth SET password='forbidden' WHERE id=1";
const q3 = `SELECT name FROM visible WHERE id = ${id}`;'''})
    (root / 'alias.sql').symlink_to(tmp_path / 'outside.sql')
    links = []
    frontend_sql.augment(root, nodes, links, files=['alias.sql'])
    assert {n['label'] for n in nodes if n['id'].startswith('sql:')} == {'visible', 'visible.name', 'visible.id'}
    assert 'forbidden' not in str(nodes)


def test_sql_does_not_promote_aliases_and_parameters_to_columns(tmp_path):
    nodes = _files(tmp_path, {'report.sql': '''
SELECT t."name" AS display_name, sum(t.amount) total
FROM "transactions" t
WHERE t.tenant_id = @Tenant AND t.note <> 'JOIN accidental ON true'
GROUP BY display_name ORDER BY total DESC;
UPDATE u SET u.active = 0 FROM dbo.users AS u JOIN flags f ON f.user_id = u.id;
'''})
    links = []
    frontend_sql.augment(tmp_path, nodes, links)
    rels = _relations(nodes, links)
    assert {c for src, r, c in rels if src == 'report.sql' and r == 'reads_column'} == {
        'transactions.name', 'transactions.amount', 'transactions.tenant_id', 'transactions.note',
        'flags.user_id', 'dbo.users.id'}
    assert ('report.sql', 'writes_column', 'dbo.users.active') in rels
    assert ('report.sql', 'writes_table', 'dbo.users') in rels


def test_vanilla_store_and_generic_selector(tmp_path):
    nodes = _files(tmp_path, {'screen.tsx': '''
import { createStore, useStore } from 'zustand';
const preferences = createStore<Preferences>()((set) => ({compact: false, size: 10}));
function Preview() {
  const compact = useStore(preferences, s => s.compact);
  return <aside>{compact}</aside>;
}
function Editor() {
  return <button onClick={() => preferences.setState(p => ({ size: p.size + 1 }))}/>;
}
'''})
    links = []
    frontend_sql.augment(tmp_path, nodes, links)
    rels = _relations(nodes, links)
    assert ('preferences.compact', 'may_rerender', 'Preview') in rels
    assert ('preferences.size', 'may_rerender', 'Preview') not in rels
    assert ('Editor', 'writes_state', 'preferences.size') in rels
    assert ('Editor', 'reads_state', 'preferences.size') in rels
