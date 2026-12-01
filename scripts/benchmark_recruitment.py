"""Measure local list and retrieval on bounded, isolated synthetic databases."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from statistics import median, quantiles
import sys
from time import perf_counter, process_time
from uuid import uuid4

from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.app.core.config import ROOT, Settings
from backend.app.core.embedding import lexical_vector
from backend.app.core.migrations import config_for
from backend.app.core.security import passwords
from backend.app.db import make_engine
from backend.app.main import create_app
from backend.app.models import Candidate, User
from backend.app.resume_models import AsyncTask, ResumeBatch, ResumeChunk, ResumeUpload


def percentile(values, p):
    if len(values) == 1:
        return values[0]
    return quantiles(values, n=100, method="inclusive")[int(p * 100) - 1]


def process_highwater_bytes():
    try:
        import resource
    except ImportError:
        return None
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return usage if sys.platform == "darwin" else usage * 1024


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, choices=(300, 1000, 3000), default=300)
    parser.add_argument("--concurrency", type=int, choices=range(1, 11), default=10)
    parser.add_argument("--requests", type=int, choices=range(10, 61), default=60)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    directory = ROOT / ".runtime" / ("benchmark-" + uuid4().hex[:8])
    directory.mkdir(parents=True)
    settings = replace(Settings.load(), profile="local", database_url="sqlite:///" + str(directory / "bench.db"),
                       storage_path=directory / "objects", external_ai_enabled=False, langfuse_url="")
    engine = make_engine(settings.database_url)
    config = config_for()
    count = args.count
    password = uuid4().hex + uuid4().hex
    with engine.connect() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, "head")
    with Session(engine) as db:
        actor = User(username="benchmark_hr", name="SYNTHETIC", role="hr",
                     password_hash=passwords.hash(password))
        db.add(actor)
        db.flush()
        batch = ResumeBatch(created_by=actor.id, synthetic=True, model_authorized=False, upload_count=0)
        db.add(batch)
        candidates = [Candidate(name=f"SYNTHETIC {index:03}", synthetic=True) for index in range(count)]
        db.add_all(candidates)
        db.flush()
        uploads = [ResumeUpload(batch_id=batch.id, candidate_id=candidate.id, filename="synthetic.txt",
                                media_type="text/plain", size_bytes=40, status="confirmed") for candidate in candidates]
        db.add_all(uploads)
        db.flush()
        for index, upload in enumerate(uploads):
            text = (f"Amazon US Listing 优化和广告实验 {index}" if index % 9 == 0
                    else f"仓库管理和供应商交接 Inventory {index}")
            db.add(AsyncTask(upload_id=upload.id, kind="index", status="succeeded", trace_id=uuid4().hex))
            db.add(ResumeChunk(upload_id=upload.id, ordinal=0, text=text, evidence={"quote": text, "source": "line:2"},
                               embedding=lexical_vector(text), embedding_revision="lexical-hash-256-v1"))
        db.commit()
    engine.dispose()

    with TestClient(create_app(settings)) as client:
        auth = client.post("/api/v1/auth/login", json={"username": "benchmark_hr", "password": password})
        auth.raise_for_status()
        headers = {"Authorization": "Bearer " + auth.json()["access_token"]}

        sql_times = []
        db_engine = client.app.state.engine

        @event.listens_for(db_engine, "before_cursor_execute")
        def start_sql(conn, cursor, statement, parameters, context, executemany):
            context._benchmark_start = perf_counter()

        @event.listens_for(db_engine, "after_cursor_execute")
        def record_sql(conn, cursor, statement, parameters, context, executemany):
            sql_times.append((perf_counter() - context._benchmark_start) * 1000)

        def run(endpoint, index):
            started = perf_counter()
            if endpoint == "list":
                result = client.get("/api/v1/candidates?limit=20", headers=headers)
                ok = result.is_success and result.json()["total"] == count
            else:
                result = client.post("/api/v1/talent-search", headers=headers, json={"query": "Listing 广告"})
                ok = result.is_success and len(result.json()["items"]) == 10
            return (perf_counter() - started) * 1000, ok

        report = {"engine": "SQLite", "data": "synthetic", "count": count, "concurrency": args.concurrency,
                  "requests_per_endpoint": args.requests, "endpoints": {}}
        for endpoint in ("list", "search"):
            _, warmed = run(endpoint, 0)
            assert warmed
            sql_times.clear()
            started, cpu_started = perf_counter(), process_time()
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                outcomes = list(pool.map(lambda index: run(endpoint, index), range(args.requests)))
            elapsed = perf_counter() - started
            samples = [duration for duration, _ in outcomes]
            errors = sum(not ok for _, ok in outcomes)
            numbers = {
                "p50_ms": median(samples), "p95_ms": percentile(samples, .95), "p99_ms": percentile(samples, .99),
                "requests_per_second": args.requests / elapsed, "errors": errors, "error_rate": errors / args.requests,
                "process_cpu_seconds": process_time() - cpu_started, "process_peak_rss_bytes": process_highwater_bytes(),
                "sql_count": len(sql_times), "sql_p95_ms": percentile(sql_times, .95) if sql_times else None,
            }
            report["endpoints"][endpoint] = numbers
            print(f"{endpoint} resumes={count} concurrency={args.concurrency} "
                  f"n={len(samples)} p50_ms={numbers['p50_ms']:.1f} p95_ms={numbers['p95_ms']:.1f} "
                  f"p99_ms={numbers['p99_ms']:.1f} rps={numbers['requests_per_second']:.1f} errors={errors}")
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    baseline = (count, args.concurrency, args.requests) == (300, 10, 60)
    return int(any(row["errors"] for row in report["endpoints"].values())
               or (baseline and report["endpoints"]["list"]["p95_ms"] > 500))

if __name__ == "__main__":
    raise SystemExit(main())
