from oscar import work_cache

def test_cache_expiration_and_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("OSCAR_CONFIG_PATH", str(tmp_path / "settings.json"))
    payload = {"id": "a", "relations": [], "type": "Song"}
    work_cache.put("a", payload, now=100)
    assert work_cache.get("a", now=101) == payload
    assert work_cache.get("a", now=100 + work_cache.TTL) is None
    work_cache.put("b", payload, now=100)
    assert work_cache.get("b", now=101) is None
    work_cache.put("c", {"id": "c"}, now=100)
    assert work_cache.get("c", now=101) is None
