"""Durable SQL queue shared by the local and Compose worker processes."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
import logging
from threading import Event, Thread
from time import sleep
from uuid import uuid4

import httpx
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..core.ai_client import ModelError, OpenAICompatible
from ..core.config import Settings
from ..core.embedding import embed
from ..core.privacy import has_private
from ..core.storage import LocalStorage, MinioStorage
from ..core.tracing import Trace
from ..db import make_engine
from ..models import ResumeFile, utcnow
from ..resume_models import AsyncTask, ResumeBatch, ResumeChunk, ResumeUpload
from .documents import DocumentError, extract_document
from .structured import PROMPT_VERSION, extract_professional_facts

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LEASE_DURATION = timedelta(minutes=2)
HEARTBEAT_SECONDS = 30


def enqueue(db, upload, kind, trace_id):
    task = AsyncTask(upload_id=upload.id, kind=kind, trace_id=trace_id)
    db.add(task)
    return task


def claim(engine):
    with Session(engine) as db, db.begin():
        now = utcnow()
        ready = or_(
            and_(AsyncTask.status == "queued", AsyncTask.available_at <= now),
            and_(AsyncTask.status == "running", AsyncTask.lease_until <= now),
        )
        candidate = select(AsyncTask.id, AsyncTask.attempts).where(ready).order_by(
            AsyncTask.available_at, AsyncTask.id).limit(1)
        if engine.dialect.name == "postgresql":
            candidate = candidate.with_for_update(skip_locked=True)
        row = db.execute(candidate).first()
        if row is None:
            return None
        token = uuid4().hex
        result = db.execute(update(AsyncTask).where(AsyncTask.id == row.id, ready,
                             AsyncTask.attempts == row.attempts).values(status="running",
                             lease_token=token, lease_until=now + LEASE_DURATION,
                             attempts=row.attempts + 1))
        return (row.id, token) if result.rowcount == 1 else None


def live_lease(task_id, token, now):
    return and_(AsyncTask.id == task_id, AsyncTask.status == "running", AsyncTask.lease_token == token,
                AsyncTask.lease_until > now)


def renew_lease(engine, task_id, token):
    with Session(engine) as db, db.begin():
        now = utcnow()
        changed = db.execute(update(AsyncTask).where(live_lease(task_id, token, now))
                             .values(lease_until=now + LEASE_DURATION))
        return changed.rowcount == 1


@contextmanager
def maintain_lease(engine, task_id, token):
    stop = Event()

    def heartbeat():
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                if not renew_lease(engine, task_id, token):
                    return
            except SQLAlchemyError as exc:
                logger.warning("worker lease heartbeat failed task=%s type=%s", task_id, type(exc).__name__)

    thread = Thread(target=heartbeat, name="resume-lease", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)


def read_source(storage, key, digest, size):
    try:
        raw = storage.read(key)
    except Exception as exc:
        raise ModelError("STORAGE_READ_FAILED", retryable=True) from exc
    if len(raw) != size or sha256(raw).hexdigest() != digest:
        raise DocumentError("FILE_INTEGRITY_MISMATCH")
    return raw


def process(engine, storage, settings, task_id, token):
    with Session(engine) as db:
        task = db.scalar(select(AsyncTask).where(live_lease(task_id, token, utcnow())))
        if not task:
            return
        upload = db.get(ResumeUpload, task.upload_id)
        batch = db.get(ResumeBatch, upload.batch_id)
        file = db.get(ResumeFile, upload.file_id) if upload.file_id else None
        key = file.object_key if file else upload.id.replace("-", "")
        authorized = settings.external_ai_enabled and batch.model_authorized
        db.expunge_all()

    trace = Trace(settings, task.trace_id)
    try:
        with maintain_lease(engine, task_id, token):
            execute_task(engine, storage, settings, task, upload, key, authorized, trace)
    finally:
        trace.flush()


def execute_task(engine, storage, settings, task, upload, key, authorized, trace):
    blocks, evidence, vectors = [], [], []
    error, retryable = None, False
    try:
        if task.attempts > MAX_ATTEMPTS:
            raise DocumentError("TASK_INTERRUPTED")
        if task.kind == "parse":
            with trace.step("resume.document_extract", bytes=upload.size_bytes) as metadata:
                raw = read_source(storage, key, upload.digest, upload.size_bytes)
                blocks = extract_document(upload.filename, raw)
                metadata["blocks"] = len(blocks)
            if authorized:
                with trace.step("resume.structured_extract", model=settings.chat_model,
                                prompt_version=PROMPT_VERSION) as metadata:
                    with httpx.Client() as client:
                        model = OpenAICompatible(client, settings.model_url, settings.model_key, settings.chat_model,
                                                 timeout=settings.model_timeout)
                        result = extract_professional_facts(blocks, model, external_processing_authorized=True)
                    evidence = [asdict(item) for item in result.evidence]
                    metadata.update(prompt_tokens=result.usage.prompt_tokens,
                                    completion_tokens=result.usage.completion_tokens)
        elif task.kind == "index" and upload.evidence:
            with trace.step("resume.index", chunks=len(upload.evidence)) as metadata:
                quotes = [item["quote"] for item in upload.evidence]
                if any(has_private(quote) for quote in quotes):
                    raise DocumentError("INDEX_PRIVATE_EVIDENCE")
                revision, values = embed(settings, quotes, authorized=authorized)
                metadata["embedding_revision"] = revision
                vectors = [
                    ResumeChunk(upload_id=upload.id, ordinal=number, text=item["quote"],
                                evidence=item, embedding=vector, embedding_revision=revision)
                    for number, (item, vector) in enumerate(zip(upload.evidence, values, strict=True))
                ]
    except (DocumentError, ModelError) as exc:
        error, retryable = exc.code, getattr(exc, "retryable", False)
    except Exception as exc:
        logger.error("worker error trace=%s type=%s", task.trace_id, type(exc).__name__)
        error, retryable = "TASK_INTERNAL_ERROR", True

    with trace.step("resume.task_write", task_kind=task.kind, attempt=task.attempts) as metadata, \
            Session(engine) as db, db.begin():
        retry = error and retryable and task.attempts < MAX_ATTEMPTS
        status = "queued" if retry else ("failed" if error else "succeeded")
        metadata.update(task_status=status, error_code=error)
        now = utcnow()
        result = db.execute(update(AsyncTask).where(live_lease(task.id, task.lease_token, now)).values(
            status=status, error=error,
            lease_token=None, lease_until=None,
            available_at=now + timedelta(seconds=2 ** task.attempts) if retry else now))
        if result.rowcount != 1:
            metadata["task_status"] = "lease_replaced"
            return
        if task.kind == "parse":
            changes = {"blocks": [asdict(block) for block in blocks]} if blocks else {}
            if not retry:
                changes.update(status="parse_failed" if error else "review_pending",
                               error=error, evidence=evidence)
            if changes:
                db.execute(update(ResumeUpload).where(ResumeUpload.id == upload.id,
                           ResumeUpload.status == "queued").values(**changes, version=ResumeUpload.version + 1))
        elif not error:
            db.add_all(vectors)


def run_once(engine, storage, settings):
    acquired = claim(engine)
    if not acquired:
        return False
    process(engine, storage, settings, *acquired)
    return True


def main():
    logging.basicConfig(level=logging.INFO)
    settings = Settings.load()
    engine = make_engine(settings.database_url)
    storage = LocalStorage(settings.storage_path) if settings.profile == "local" else MinioStorage(settings)
    try:
        while True:
            try:
                if not run_once(engine, storage, settings):
                    sleep(0.75)
            except Exception as exc:
                logger.error("worker iteration failed: %s", type(exc).__name__)
                sleep(3)
    except KeyboardInterrupt:
        pass
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
