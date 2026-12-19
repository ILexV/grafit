"""Заливка графа из полей Redis до и после 0.2, без сетевых обращений и весов."""
import json
from types import SimpleNamespace

import numpy as np
import pytest

from grafit import common, index, pipeline
from tests.test_pipeline import _Database, home


_MODEL = 'local-e5'
_VERSION = '1.0'


class _Redis:
    def __init__(self):
        self.fields = {}
        self.reads = []

    def hmget(self, name, keys):
        self.reads.extend(keys)
        return [self.fields.get(key) for key in keys]

    def hset(self, name, mapping):
        self.fields.update(mapping)


class _Remote(common.RemoteEmbedder):
    def __init__(self):
        super().__init__('http://localhost', _MODEL)
        self.texts = []

    def embed(self, texts, **kw):
        self.texts.extend(texts)
        for text in texts:
            yield _vector(text)


def _vector(text):
    return np.array([1., int(text.split()[-1]) + 1.], dtype=np.float32)


@pytest.fixture
def upgrade(home, monkeypatch):
    root = home.parent / 'p'
    out = root / 'graphify-out'
    out.mkdir(parents=True)
    nodes = [dict(id=str(i), label=f'symbol {i}') for i in range(34)]
    (out / 'graph.json').write_text(json.dumps({'nodes': nodes}))
    passages = ['passage: ' + node['label'] for node in nodes]
    old = [common.text_hash(_MODEL, text) for text in passages]
    new = [common.text_hash(f'{_MODEL}\\0{_VERSION}', text) for text in passages]
    redis, db, emb = _Redis(), _Database(), _Remote()
    common.emb_cache_put(redis, _MODEL, {k: _vector(t) for k, t in zip(old, passages)})
    health = {'status': 'ok', 'model': _MODEL, 'dim': 2, 'fastembed': _VERSION}
    common.save_config({'model': _MODEL, 'dim': 2, 'is_e5': True, 'fastembed': _VERSION})
    # У графов до 0.2 в meta.json отсутствовал fastembed, но он уже был в config.json.
    common.save_meta('p', model=_MODEL, dim=2, db_host='localhost', db_port=6399)
    monkeypatch.setattr(common, 'connect', lambda *a: db)
    monkeypatch.setattr(common, 'emb_redis', lambda *a: redis)
    monkeypatch.setattr(common, 'make_embedder', lambda *a, **kw: emb)
    monkeypatch.setattr(common, '_probe_embed', lambda url: health)
    monkeypatch.setattr(index, '_installed_version', lambda: _VERSION)
    return SimpleNamespace(root=root, old=old, new=new, redis=redis, emb=emb, db=db,
                           health=health, passages=passages)


def test_partial_upgrade_validates_sample_migrates_missing_fields_once(upgrade, monkeypatch):
    u = upgrade
    present, absent = 0, 12
    u.redis.fields[u.new[present]] = u.redis.fields[u.old[present]]
    del u.redis.fields[u.old[absent]]
    before = dict(u.redis.fields)
    index.index_project(u.root, batch=4)
    assert u.old[present] not in u.redis.reads
    assert len(u.emb.texts) == 9 and u.passages[absent] in u.emb.texts
    assert u.passages[present] not in u.emb.texts
    assert before.items() <= u.redis.fields.items()
    assert pipeline.progress()[0]['migrated'] == 32
    for key, text in zip(u.new, u.passages):
        assert u.redis.fields[key] == _vector(text).tobytes()
    monkeypatch.setattr(common, 'make_embedder', lambda *a, **kw: pytest.fail('повторный вызов модели'))
    u.redis.reads.clear()
    index.index_project(u.root, force=True)
    assert set(u.redis.reads) == set(u.new)
    assert common.load_meta()['p']['fastembed'] == _VERSION


@pytest.mark.parametrize('reason', ['model', 'dim', 'fastembed', 'db_port', 'unknown-version', 'no-cache'])
def test_incompatible_metadata_and_explicit_no_cache_never_read_legacy(upgrade, reason):
    u = upgrade
    if reason == 'unknown-version':
        common.save_config({'model': _MODEL, 'dim': 2})
    elif reason == 'no-cache':
        u.redis.fields[u.new[0]] = _vector('wrong 100').tobytes()
    else:
        common.save_meta('p', **{reason: {'model': 'old', 'dim': 3, 'fastembed': '0.7', 'db_port': 1}[reason]})
    index.index_project(u.root, no_cache=reason == 'no-cache')
    assert not set(u.old).intersection(u.redis.reads)
    assert len(u.emb.texts) == len(u.passages)
    assert u.redis.fields[u.new[0]] == _vector(u.passages[0]).tobytes()
    assert pipeline.progress()[0]['migrated'] == 0


@pytest.mark.parametrize('bad', [b'bad', np.array([1.], dtype='f').tobytes(),
                                 np.array([1., np.nan], dtype='f').tobytes(),
                                 np.array([1., 88.], dtype='f').tobytes()])
def test_bad_sample_blocks_the_whole_legacy_set_without_recomputing_probe(upgrade, bad):
    u = upgrade
    u.redis.fields[u.old[-1]] = bad
    # Дополнительное правдоподобное, но неверное значение вне пробы.
    u.redis.fields[u.old[3]] = _vector('wrong 101').tobytes()
    index.index_project(u.root)
    assert sorted(u.emb.texts) == sorted(u.passages)
    assert pipeline.progress()[0]['migrated'] == 0
    assert u.redis.fields[u.old[-1]] == bad
    assert u.redis.fields[u.new[3]] == _vector(u.passages[3]).tobytes()
    assert u.redis.fields[u.new[-1]] == _vector(u.passages[-1]).tobytes()


@pytest.mark.parametrize('key,value', [('fastembed', '2.0'), ('fastembed', None), ('dim', 4), ('model', 'other')])
def test_service_mismatch_cannot_promote_or_publish_anything(upgrade, key, value):
    u = upgrade
    u.health[key] = value
    with pytest.raises(RuntimeError):
        index.index_project(u.root)
    assert not u.db.live and not u.emb.texts
    assert not set(u.new).intersection(u.redis.fields)
