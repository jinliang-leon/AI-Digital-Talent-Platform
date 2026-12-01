"""Exercise real row locking in an isolated schema on the ephemeral CI database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from backend.app.ai_resume import worker
from backend.app.core.config import Settings
from backend.app.db import Base, make_engine
from backend.app.models import User, utcnow
from backend.app.resume_models import AsyncTask, ResumeBatch, ResumeUpload


@pytest.fixture
def isolated_queue():
    if os.environ.get("TALENT_RUN_POSTGRES_TEST") != "1":
        pytest.skip("Only run on the isolated PostgreSQL test service")
    settings = Settings.load()
    assert settings.profile == "compose"
    schema = "test_queue_" + uuid4().hex
    engine = make_engine(settings.database_url).execution_options(schema_translate_map={None: schema})
    with engine.begin() as conn:
        conn.execute(CreateSchema(schema))
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
        engine.dispose()


def test_postgresql_concurrent_claim_and_expiry(isolated_queue):
    engine = isolated_queue
    with Session(engine) as db, db.begin():
        actor = User(username="fixture-hr", name="SYNTHETIC", role="hr", password_hash="not-a-login-password")
        db.add(actor)
        db.flush()
        batch = ResumeBatch(created_by=actor.id, synthetic=True, model_authorized=False)
        db.add(batch)
        db.flush()
        upload = ResumeUpload(batch_id=batch.id, filename="synthetic.txt", media_type="text/plain",
                              size_bytes=1, status="queued")
        db.add(upload)
        db.flush()
        task = AsyncTask(upload_id=upload.id, kind="parse", trace_id=uuid4().hex)
        db.add(task)
        db.flush()
        task_id = task.id

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: worker.claim(engine), range(4)))
    owners = [claim for claim in claims if claim is not None]
    assert len(owners) == 1 and owners[0][0] == task_id
    _, first_token = owners[0]
    assert worker.renew_lease(engine, task_id, first_token)
    with Session(engine) as db, db.begin():
        db.get(AsyncTask, task_id).lease_until = utcnow() - timedelta(seconds=1)

    assert not worker.renew_lease(engine, task_id, first_token)
    again = worker.claim(engine)
    assert again[0] == task_id and again[1] != first_token
    assert not worker.renew_lease(engine, task_id, first_token)
    assert worker.renew_lease(engine, *again)
