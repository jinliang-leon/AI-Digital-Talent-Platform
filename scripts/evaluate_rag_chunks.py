"""Compare availability of exact gold excerpts before RAG generation."""
import argparse
from dataclasses import dataclass
import json
from math import ceil
from pathlib import Path
from statistics import fmean, median
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app.core.embedding import lexical_vector
from backend.app.core.retrieval import rank
from backend.app.modules.knowledge import chunk_text

LEXICAL = "lexical-hash-256-v1"
DATASET = ROOT / "datasets" / "synthetic" / "rag_chunks.json"
CONFIGS = ((800, 0), (320, 0), (320, 80), (800, 100))


@dataclass
class Passage:
    key: str
    text: str
    document_id: str
    embedding: list[float]
    embedding_revision: str = LEXICAL


def compare(data, size, overlap, k):
    passages = [Passage(doc["id"] + ":" + location, safe, doc["id"], lexical_vector(safe))
                for doc in data["documents"]
                for location, _, safe in chunk_text(doc["text"], size=size, overlap=overlap)]
    times, ranks, observations = [], [], []
    unanswerable_returned = 0
    for case in data["questions"]:
        query = case["query"]
        started = perf_counter()
        ranked = rank(query, passages, {LEXICAL: lexical_vector(query)}, result_limit=k)
        times.append((perf_counter() - started) * 1000)
        if case["document_id"] is None:
            unanswerable_returned += bool(ranked)
            first = None
        else:
            first = next((position for position, (passage, _) in enumerate(ranked, 1)
                          if passage.document_id == case["document_id"] and case["quote"] in passage.text), 0)
            ranks.append(first)
        observations.append({"query": query, "gold_document": case["document_id"], "gold_quote": case["quote"],
                             "first_exact_passage": first, "results": [row.key for row, _ in ranked]})
    return {"size": size, "overlap": overlap, "k": k, "chunks": len(passages),
            "answerable": len(ranks), "exact_quote_recall": fmean(1 if value else 0 for value in ranks),
            "mrr": fmean(1 / value if value else 0 for value in ranks),
            "unanswerable": len(observations) - len(ranks), "unanswerable_with_results": unanswerable_returned,
            "p50_ms": median(times), "p95_ms": sorted(times)[ceil(.95 * len(times)) - 1],
            "observations": observations}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, default=ROOT / ".runtime" / "rag-chunks.json")
    args = parser.parse_args()
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    results = [compare(dataset, size, overlap, k) for size, overlap in CONFIGS for k in (3, 6)]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps({"dataset_version": dataset["version"], "results": results},
                                     ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for row in results:
        print("chunks size={size} overlap={overlap} k={k} recall={exact_quote_recall:.3f} "
              "mrr={mrr:.3f} p95_ms={p95_ms:.3f}".format(**row))


if __name__ == "__main__":
    main()
