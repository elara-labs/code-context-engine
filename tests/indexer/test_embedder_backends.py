"""Tests for the pluggable embedding backends (fastembed + Ollama).

These exercise the auto-detect factory, the Ollama HTTP path (mocked), the
error message when neither backend is available, and dimension-mismatch
detection on the manifest. The real fastembed path is covered by the
existing test_embedder.py.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from context_engine.indexer.embedder import (
    Embedder,
    FastembedBackend,
    OllamaBackend,
    select_backend,
    _fastembed_available,
    _ollama_available,
)
from context_engine.indexer.manifest import Manifest
from context_engine.models import Chunk, ChunkType


# ── Auto-detect ──────────────────────────────────────────────────────────


def test_select_backend_prefers_fastembed_when_available(monkeypatch):
    monkeypatch.delenv("CCE_EMBED_BACKEND", raising=False)
    monkeypatch.setattr(
        "context_engine.indexer.embedder._fastembed_available", lambda: True
    )
    monkeypatch.setattr(
        "context_engine.indexer.embedder._ollama_available", lambda url=None: True
    )
    with patch.object(FastembedBackend, "__init__", return_value=None) as init_mock:
        fake = FastembedBackend.__new__(FastembedBackend)
        fake.name = "fastembed"
        fake.dimension = 384
        fake.model_name = "x"
        with patch(
            "context_engine.indexer.embedder.FastembedBackend",
            return_value=fake,
        ) as ctor:
            backend = select_backend(model_name="m")
        assert backend is fake
        ctor.assert_called_once()
    _ = init_mock  # silence unused


def test_select_backend_falls_back_to_ollama(monkeypatch):
    monkeypatch.delenv("CCE_EMBED_BACKEND", raising=False)
    monkeypatch.setattr(
        "context_engine.indexer.embedder._fastembed_available", lambda: False
    )
    monkeypatch.setattr(
        "context_engine.indexer.embedder._ollama_available", lambda url=None: True
    )
    fake = OllamaBackend.__new__(OllamaBackend)
    fake.name = "ollama"
    fake.dimension = 768
    fake.model_name = "nomic-embed-text"
    with patch(
        "context_engine.indexer.embedder.OllamaBackend", return_value=fake
    ):
        backend = select_backend()
    assert backend is fake


def test_select_backend_errors_when_neither_available(monkeypatch):
    monkeypatch.delenv("CCE_EMBED_BACKEND", raising=False)
    monkeypatch.setattr(
        "context_engine.indexer.embedder._fastembed_available", lambda: False
    )
    monkeypatch.setattr(
        "context_engine.indexer.embedder._ollama_available", lambda url=None: False
    )
    with pytest.raises(RuntimeError) as exc:
        select_backend()
    msg = str(exc.value)
    assert "code-context-engine[local]" in msg
    assert "Ollama" in msg


def test_env_var_forces_backend(monkeypatch):
    """CCE_EMBED_BACKEND=ollama forces Ollama even if fastembed is available."""
    monkeypatch.setenv("CCE_EMBED_BACKEND", "ollama")
    monkeypatch.setattr(
        "context_engine.indexer.embedder._fastembed_available", lambda: True
    )
    fake = OllamaBackend.__new__(OllamaBackend)
    fake.name = "ollama"
    fake.dimension = 768
    fake.model_name = "nomic-embed-text"
    with patch(
        "context_engine.indexer.embedder.OllamaBackend", return_value=fake
    ) as ctor:
        backend = select_backend()
    assert backend.name == "ollama"
    ctor.assert_called_once()


def test_unknown_backend_value_raises(monkeypatch):
    """A typo in CCE_EMBED_BACKEND used to silently auto-detect — now it
    raises so misconfiguration is visible (Copilot review on #68)."""
    monkeypatch.setenv("CCE_EMBED_BACKEND", "falstembed")
    with pytest.raises(RuntimeError, match="Unknown embedding backend"):
        select_backend()


def test_unknown_backend_via_prefer_raises(monkeypatch):
    monkeypatch.delenv("CCE_EMBED_BACKEND", raising=False)
    with pytest.raises(RuntimeError, match="Unknown embedding backend"):
        select_backend(prefer="nonsense")


# ── OllamaBackend HTTP plumbing ─────────────────────────────────────────


class _MockResp:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_ollama_backend_pulls_missing_model(monkeypatch):
    """If /api/tags reports the model is not pulled, _ensure_model calls /api/pull."""
    pulled = []

    def fake_get(url, timeout=None):
        # No models installed yet.
        return _MockResp({"models": []})

    def fake_post(url, json=None, timeout=None):
        # The probe embed after pull returns a single 768-dim vector.
        if url.endswith("/api/embed"):
            return _MockResp({"embeddings": [[0.0] * 768]})
        raise AssertionError(f"unexpected POST to {url}")

    class _StreamCtx:
        def __init__(self, *a, **kw):
            pulled.append((a, kw))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            return iter([json.dumps({"status": "pulling"})])

        def raise_for_status(self):
            pass

    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr("httpx.post", fake_post)
    monkeypatch.setattr("httpx.stream", lambda *a, **kw: _StreamCtx(*a, **kw))

    backend = OllamaBackend(model_name="nomic-embed-text")
    assert backend.dimension == 768
    assert backend.name == "ollama"
    assert len(pulled) == 1  # /api/pull was invoked exactly once


def test_ollama_backend_skips_pull_when_model_present(monkeypatch):
    """If the model is already pulled, /api/pull is never called."""
    pulled = []

    def fake_get(url, timeout=None):
        return _MockResp({"models": [{"name": "nomic-embed-text:latest"}]})

    def fake_post(url, json=None, timeout=None):
        if url.endswith("/api/embed"):
            return _MockResp({"embeddings": [[0.0] * 768]})
        raise AssertionError(f"unexpected POST to {url}")

    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr("httpx.post", fake_post)
    monkeypatch.setattr(
        "httpx.stream", lambda *a, **kw: pulled.append((a, kw)) or MagicMock()
    )

    OllamaBackend(model_name="nomic-embed-text")
    assert pulled == []


def test_ollama_backend_embed_texts_batches(monkeypatch):
    calls = []

    def fake_get(url, timeout=None):
        return _MockResp({"models": [{"name": "nomic-embed-text"}]})

    def fake_post(url, json=None, timeout=None):
        calls.append(json["input"])
        return _MockResp(
            {"embeddings": [[float(i)] * 4 for i in range(len(json["input"]))]}
        )

    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr("httpx.post", fake_post)

    backend = OllamaBackend(model_name="nomic-embed-text")
    # The init probe is the first POST; reset and exercise embed_texts.
    calls.clear()
    out = backend.embed_texts(["a", "b", "c", "d", "e"], batch_size=2)
    assert len(out) == 5
    assert [len(c) for c in calls] == [2, 2, 1]


def test_ollama_backend_embed_query(monkeypatch):
    def fake_get(url, timeout=None):
        return _MockResp({"models": [{"name": "nomic-embed-text"}]})

    def fake_post(url, json=None, timeout=None):
        return _MockResp({"embeddings": [[0.1, 0.2, 0.3]]})

    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr("httpx.post", fake_post)

    backend = OllamaBackend(model_name="nomic-embed-text")
    vec = backend.embed_query("hello")
    assert vec == [0.1, 0.2, 0.3]


def test_ollama_backend_surfaces_http_error_on_tags(monkeypatch):
    """A reachable-but-erroring Ollama (e.g. 500) used to be misreported
    as 'not reachable'. Now the status code is surfaced (Copilot review)."""
    import httpx

    class _ErrResp:
        status_code = 500

        def raise_for_status(self):
            raise httpx.HTTPStatusError(
                "server error",
                request=httpx.Request("GET", "http://x"),
                response=httpx.Response(500),
            )

        def json(self):
            return {}

    monkeypatch.setattr("httpx.get", lambda url, timeout=None: _ErrResp())
    with pytest.raises(RuntimeError, match="HTTP 500"):
        OllamaBackend(model_name="nomic-embed-text")


def test_ollama_backend_pull_has_bounded_timeout(monkeypatch):
    """/api/pull must never use timeout=None — that's exactly the hang
    risk the reviewer flagged (Copilot review)."""
    captured: dict[str, object] = {}

    def fake_get(url, timeout=None):
        return _MockResp({"models": []})

    def fake_post(url, json=None, timeout=None):
        if url.endswith("/api/embed"):
            return _MockResp({"embeddings": [[0.0] * 4]})
        raise AssertionError(url)

    class _StreamCtx:
        def __init__(self, *a, **kw):
            captured.update(kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            return iter([])

        def raise_for_status(self):
            pass

    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr("httpx.post", fake_post)
    monkeypatch.setattr("httpx.stream", lambda *a, **kw: _StreamCtx(*a, **kw))

    OllamaBackend(model_name="nomic-embed-text")
    timeout = captured.get("timeout")
    assert timeout is not None, "pull must use a bounded timeout"
    assert isinstance(timeout, (int, float))
    assert 0 < float(timeout) <= 3600, (
        f"pull timeout looks unreasonable: {timeout!r}"
    )


def test_ollama_backend_pull_timeout_env_override(monkeypatch):
    monkeypatch.setenv("CCE_OLLAMA_PULL_TIMEOUT", "30")
    captured: dict[str, object] = {}

    def fake_get(url, timeout=None):
        return _MockResp({"models": []})

    def fake_post(url, json=None, timeout=None):
        return _MockResp({"embeddings": [[0.0] * 4]})

    class _StreamCtx:
        def __init__(self, *a, **kw):
            captured.update(kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            return iter([])

        def raise_for_status(self):
            pass

    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr("httpx.post", fake_post)
    monkeypatch.setattr("httpx.stream", lambda *a, **kw: _StreamCtx(*a, **kw))

    OllamaBackend(model_name="nomic-embed-text")
    assert float(captured["timeout"]) == 30.0


# ── Embedder integration ────────────────────────────────────────────────


class _StubBackend:
    name = "stub"
    model_name = "stub-model"
    dimension = 4

    def __init__(self):
        self.queries = 0

    def embed_texts(self, texts, batch_size=64):
        return [[float(i)] * 4 for i, _ in enumerate(texts)]

    def iter_embed(self, texts, batch_size=64):
        for i, _ in enumerate(texts):
            yield [float(i)] * 4

    def embed_query(self, query):
        self.queries += 1
        return [0.5, 0.5, 0.5, 0.5]


def test_embedder_delegates_to_supplied_backend():
    chunks = [
        Chunk(id="c1", content="a", chunk_type=ChunkType.FUNCTION,
              file_path="x.py", start_line=1, end_line=1, language="python"),
        Chunk(id="c2", content="b", chunk_type=ChunkType.FUNCTION,
              file_path="x.py", start_line=2, end_line=2, language="python"),
    ]
    emb = Embedder(backend=_StubBackend())
    emb.embed(chunks)
    assert chunks[0].embedding == [0.0] * 4
    assert chunks[1].embedding == [1.0] * 4
    assert emb.backend_name == "stub"
    assert emb.dimension == 4


def test_embedder_query_uses_backend():
    emb = Embedder(backend=_StubBackend())
    assert list(emb.embed_query("q")) == [0.5, 0.5, 0.5, 0.5]


def test_cache_salt_encodes_backend_identity():
    """Cache salt must include both backend name AND model so a
    fastembed↔Ollama swap invalidates cached vectors (Copilot review)."""
    emb = Embedder(backend=_StubBackend())
    salt = emb.cache_salt
    assert "stub" in salt
    assert "stub-model" in salt


def test_attach_cache_late_binding(tmp_path):
    """The pipeline creates the embedder first (so it can read cache_salt),
    then constructs the cache, then attaches it back."""
    from context_engine.indexer.embedding_cache import EmbeddingCache
    from context_engine.models import Chunk, ChunkType

    emb = Embedder(backend=_StubBackend())
    cache = EmbeddingCache(tmp_path / "c.db", model_name=emb.cache_salt)
    emb.attach_cache(cache)

    chunk = Chunk(
        id="c1", content="hello", chunk_type=ChunkType.FUNCTION,
        file_path="x.py", start_line=1, end_line=1, language="python",
    )
    emb.embed([chunk])
    # Subsequent embed on the same content must come from cache,
    # not the backend (StubBackend always returns float(i) so a cache
    # miss would still match — verify by checking the cache has the entry).
    h = cache.content_hash("hello")
    assert h in cache.get_batch([h])


# ── Manifest dimension migration ────────────────────────────────────────


def test_manifest_persists_embedding_dim(tmp_path):
    path = tmp_path / "manifest.json"
    m1 = Manifest(manifest_path=path)
    m1.embedding_dim = 384
    m1.update("a.py", "hash_a")
    m1.save()
    m2 = Manifest(manifest_path=path)
    assert m2.embedding_dim == 384


def test_manifest_clear_entries_drops_files(tmp_path):
    path = tmp_path / "manifest.json"
    m = Manifest(manifest_path=path)
    m.update("a.py", "h1")
    m.update("b.py", "h2")
    m.clear_entries()
    assert m.get_hash("a.py") is None
    assert m.get_hash("b.py") is None


def test_manifest_dim_defaults_to_none(tmp_path):
    """A virgin manifest reports dim=None so the migration check skips it."""
    m = Manifest(manifest_path=tmp_path / "manifest.json")
    assert m.embedding_dim is None


# ── Helper probes ───────────────────────────────────────────────────────


def test_fastembed_available_returns_bool():
    # Both True and False are acceptable; the function must not raise.
    assert isinstance(_fastembed_available(), bool)


def test_ollama_available_handles_unreachable(monkeypatch):
    def boom(*a, **kw):
        raise OSError("no route to host")

    monkeypatch.setattr("httpx.get", boom)
    assert _ollama_available("http://10.255.255.1:11434") is False


# ── Fastembed thread cap (#170) ─────────────────────────────────────────


class _FakeFastembedModel:
    captured_kwargs: list[dict] = []

    def __init__(self, model_name, **kwargs):
        type(self).captured_kwargs.append(kwargs)

    def embed(self, texts, batch_size=64, parallel=None):
        class _Vec(list):
            def tolist(self):
                return list(self)

        for _ in texts:
            yield _Vec([0.0, 0.0, 0.0, 0.0])


def _install_fake_fastembed(monkeypatch):
    import sys
    import types

    _FakeFastembedModel.captured_kwargs = []
    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = _FakeFastembedModel
    monkeypatch.setitem(sys.modules, "fastembed", fake)


def test_fastembed_backend_passes_resolved_thread_cap(monkeypatch, tmp_path):
    _install_fake_fastembed(monkeypatch)
    monkeypatch.setenv("CCE_ORT_THREADS", "2")
    monkeypatch.setattr(
        "context_engine.indexer.embedder._resolve_cache_dir", lambda: tmp_path
    )

    FastembedBackend(model_name="all-MiniLM-L6-v2")

    assert _FakeFastembedModel.captured_kwargs[0]["threads"] == 2


def test_fastembed_backend_omits_threads_when_cap_disabled(monkeypatch, tmp_path):
    _install_fake_fastembed(monkeypatch)
    monkeypatch.setenv("CCE_ORT_THREADS", "0")
    monkeypatch.setattr(
        "context_engine.indexer.embedder._resolve_cache_dir", lambda: tmp_path
    )

    FastembedBackend(model_name="all-MiniLM-L6-v2")

    assert "threads" not in _FakeFastembedModel.captured_kwargs[0]
