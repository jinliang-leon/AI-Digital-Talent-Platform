"""Compare four production ranking paths on versioned synthetic relevance judgments."""
import argparse
from dataclasses import dataclass, replace
import json
from math import ceil, log2
from pathlib import Path
from statistics import fmean, median
import sys
from time import perf_counter
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app.core.config import Settings
from backend.app.core.embedding import embed, lexical_vector
from backend.app.core.retrieval import RANKING_MODES, rank

DATASET = ROOT / "datasets" / "synthetic" / "retrieval.json"
LEXICAL = "lexical-hash-256-v1"


@dataclass
class Row:
    key: str
    text: str
    embedding: list[float]
    embedding_revision: str


def measures(ids, relevant, k):
    top = list(dict.fromkeys(ids))[:k]
    gains = [relevant.get(key, 0) for key in top]
    hits = sum(grade > 0 for grade in gains)
    reciprocal_rank = next((1 / position for position, grade in enumerate(gains, 1) if grade), 0)
    dcg = sum((2**grade - 1) / log2(position + 1) for position, grade in enumerate(gains, 1))
    best = sorted(relevant.values(), reverse=True)[:k]
    ideal = sum((2**grade - 1) / log2(position + 1) for position, grade in enumerate(best, 1))
    return {"recall": hits / len(relevant), "precision": hits / k, "mrr": reciprocal_rank, "ndcg": dcg / ideal}


def prepare_vectors(documents, queries, use_bge):
    texts = [item["text"] for item in documents] + [item["query"] for item in queries]
    if not use_bge:
        return LEXICAL, [lexical_vector(text) for text in texts]
    settings = Settings.load()
    url = urlsplit(settings.model_url)
    if url.hostname not in {"127.0.0.1", "::1", "localhost"} or not settings.external_ai_enabled:
        raise ValueError("BGE evaluation requires an explicitly enabled loopback provider")
    settings = replace(settings, embedding_model="bge-m3:latest")
    vectors = []
    for offset in range(0, len(texts), 4):
        revision, batch = embed(settings, texts[offset:offset + 4], authorized=True)
        vectors.extend(batch)
    return revision, vectors


def evaluate(dataset, revision, vectors, k):
    documents, queries = dataset["documents"], dataset["queries"]
    rows = [Row(item["id"], item["text"], vector, revision)
            for item, vector in zip(documents, vectors[:len(documents)], strict=True)]
    report = {}
    for mode in RANKING_MODES:
        cases, times, scores = [], [], []
        empty_total, empty_returned = 0, 0
        for item, vector in zip(queries, vectors[len(documents):], strict=True):
            started = perf_counter()
            results = rank(item["query"], rows, {revision: vector}, result_limit=k, mode=mode)
            times.append((perf_counter() - started) * 1000)
            ids = [row.key for row, _ in results]
            metrics = measures(ids, item["relevant"], k) if item["relevant"] else None
            if metrics is None:
                empty_total += 1
                empty_returned += bool(ids)
            else:
                scores.append(metrics)
            cases.append({"query": item["query"], "ranked": ids, "expected": item["relevant"], "metrics": metrics})
        report[mode] = {
            "metrics": {key: fmean(row[key] for row in scores) for key in scores[0]},
            "ranking_p50_ms": median(times), "ranking_p95_ms": sorted(times)[ceil(.95 * len(times)) - 1],
            "unanswerable": empty_total, "unanswerable_with_results": empty_returned, "cases": cases,
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bge", action="store_true", help="Use the configured local BGE service")
    parser.add_argument("--k", type=int, default=5, choices=range(1, 21), metavar="1–20")
    parser.add_argument("--report", type=Path, default=ROOT / ".runtime" / "retrieval.json")
    args = parser.parse_args()
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    started = perf_counter()
    revision, vectors = prepare_vectors(dataset["documents"], dataset["queries"], args.bge)
    vector_seconds = perf_counter() - started
    metrics = evaluate(dataset, revision, vectors, args.k)
    report = {"dataset_version": dataset["version"], "documents": len(dataset["documents"]),
              "queries": len(dataset["queries"]), "k": args.k, "embedding": revision,
              "vector_preparation_seconds": vector_seconds, "ranking": metrics}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"retrieval {revision}, k={args.k}, documents={report['documents']} queries={report['queries']}")
    for mode, result in metrics.items():
        numbers = " ".join(f"{key}={value:.4f}" for key, value in result["metrics"].items())
        print(f"{mode} {numbers} p95_ms={result['ranking_p95_ms']:.3f}")


if __name__ == "__main__":
    main()
