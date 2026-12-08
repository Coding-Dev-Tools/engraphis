"""Local sentence-transformers device selection and public factory wiring."""
from __future__ import annotations

import logging
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from engraphis.backends.embedder_deterministic import DeterministicEmbedder
from engraphis.backends.embedder_st import SentenceTransformerEmbedder, get_embedder, resolve_embed_device
from engraphis.config import Settings
from engraphis.factory import backend_health, create_memory_engine


def _fake_torch(*, available: bool, device_count: int = 1):
    return SimpleNamespace(
        cuda=SimpleNamespace(
            is_available=lambda: available,
            device_count=lambda: device_count,
        )
    )


def test_default_embed_device_is_unset_and_preserves_offline_behavior(monkeypatch):
    monkeypatch.delenv("ENGRAPHIS_EMBED_DEVICE", raising=False)
    monkeypatch.delenv("ENGRAPHIS_EMBED_PROVIDER", raising=False)
    monkeypatch.delenv("ENGRAPHIS_EMBED_MODEL", raising=False)

    assert resolve_embed_device() is None
    assert isinstance(get_embedder(None, 128), DeterministicEmbedder)

    cfg = Settings()
    assert cfg.embed_device == ""
    assert cfg.embed_model == "sentence-transformers/all-MiniLM-L6-v2"


def test_resolve_embed_device_auto_uses_cuda_when_available_else_cpu(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=True))
    assert resolve_embed_device("auto") == "cuda"

    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=False))
    assert resolve_embed_device("auto") == "cpu"

    # Simulate an offline/CPU-only install where torch is not importable.
    monkeypatch.setitem(sys.modules, "torch", None)
    assert resolve_embed_device("auto") == "cpu"
    assert resolve_embed_device("cpu") == "cpu"


def test_resolve_embed_device_cuda_index_and_fallback_behavior(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=True, device_count=2))
    assert resolve_embed_device("cuda") == "cuda"
    assert resolve_embed_device("cuda:1") == "cuda:1"

    with caplog.at_level(logging.WARNING, logger="engraphis"):
        assert resolve_embed_device("cuda:2", require_exact=False) == "cpu"
    assert "falling back to CPU" in caplog.text

    with pytest.raises(RuntimeError, match="no compatible CUDA GPU"):
        resolve_embed_device("cuda:2", require_exact=True)

    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=False, device_count=0))
    assert resolve_embed_device("cuda", require_exact=False) == "cpu"
    with pytest.raises(RuntimeError, match="ENGRAPHIS_EMBED_DEVICE=cpu or auto"):
        resolve_embed_device("cuda", require_exact=True)


@pytest.mark.parametrize("bad_device", ["tpu", "mps", "cuda:abc", "cuda:-1"])
def test_resolve_embed_device_rejects_invalid_selector(bad_device, caplog):
    with pytest.raises(ValueError, match="ENGRAPHIS_EMBED_DEVICE"):
        resolve_embed_device(bad_device, require_exact=True)
    with caplog.at_level(logging.WARNING, logger="engraphis"):
        assert resolve_embed_device(bad_device, require_exact=False) is None
    assert "ENGRAPHIS_EMBED_DEVICE" in caplog.text


def test_sentence_transformer_passes_resolved_cuda_device_only_when_configured(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class _FakeST:
        def __init__(self, model_name, **kwargs):
            calls.append((model_name, kwargs))

        def get_embedding_dimension(self):
            return 384

        def encode(self, texts, **_kwargs):
            return np.ones((len(texts), 384), dtype=np.float32)

    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=_FakeST)
    )
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=True))
    monkeypatch.delenv("ENGRAPHIS_EMBED_DEVICE", raising=False)

    # Default: no device kwarg passed to SentenceTransformer.
    default_emb = get_embedder("sentence-transformers/all-MiniLM-L6-v2", 384)
    assert isinstance(default_emb, SentenceTransformerEmbedder)
    assert default_emb.device is None
    assert "device" not in calls[-1][1]

    # Opt-in via ENGRAPHIS_EMBED_DEVICE=auto -> resolves to cuda when torch reports CUDA.
    monkeypatch.setenv("ENGRAPHIS_EMBED_DEVICE", "auto")
    cuda_emb = get_embedder("sentence-transformers/all-MiniLM-L6-v2", 384)
    assert isinstance(cuda_emb, SentenceTransformerEmbedder)
    assert cuda_emb.device == "cuda"
    assert calls[-1][1]["device"] == "cuda"

    # Explicit engine factory forwarding + backend_health visibility.
    engine = create_memory_engine(
        ":memory:",
        embed_model="sentence-transformers/all-MiniLM-L6-v2",
        embed_device="cuda",
    )
    try:
        health = backend_health(engine)
        assert health["embedder"]["device"] == "cuda"
    finally:
        engine.close()
