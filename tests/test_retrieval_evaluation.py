"""Contract checks for ranking ablations and relevance metrics."""
from math import log2
from types import SimpleNamespace

import pytest

from backend.app.core.retrieval import rank
from scripts.evaluate_retrieval import measures


def test_production_ranking_defaults_and_ablation_route_contract():
    rows = [
        SimpleNamespace(key="professional", text="listing fashion", embedding=[0, 1], embedding_revision="model"),
        SimpleNamespace(key="adjacent", text="catalog renovation", embedding=[1, 0], embedding_revision="model"),
    ]
    vector = {"model": [1, 0]}
    default = rank("listing", rows, vector)
    assert default == rank("listing", rows, vector, mode="hybrid_rerank")
    assert rank("listing", rows, vector, mode="keyword") == [(rows[0], ["keyword"])]
    assert rank("listing", rows, vector, mode="vector") == [(rows[1], ["vector"])]
    assert rank("listing", rows, vector, mode="hybrid") == [(rows[1], ["vector"]), (rows[0], ["keyword"])]
    assert default == [(rows[0], ["keyword"]), (rows[1], ["vector"])]


def test_retrieval_metrics_include_missing_hits_and_deduplicate():
    score = measures(["miss", "second", "second"], {"best": 3, "second": 1}, 3)
    assert score == pytest.approx({
        "recall": 0.5, "precision": 1 / 3, "mrr": 0.5, "ndcg": (1 / log2(3)) / (7 + 1 / log2(3)),
    })

def test_overlap_preserves_anchored_source_across_boundary():
    from backend.app.modules.knowledge import chunk_text

    original = "a" * 7 + "RAG" + " evidence"
    fixed = list(chunk_text(original, size=8))
    overlapping = list(chunk_text(original, size=8, overlap=3))
    assert not any("RAG" in raw for _, raw, _ in fixed)
    assert any("RAG" in raw for _, raw, _ in overlapping)
    for location, raw, safe in overlapping:
        offset = int(location.rsplit(":", 1)[1])
        assert raw == safe == original[offset:offset + len(raw)]
