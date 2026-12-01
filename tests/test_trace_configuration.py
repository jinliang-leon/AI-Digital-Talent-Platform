from types import SimpleNamespace
from uuid import uuid4

from backend.app.core.tracing import Trace


def test_malformed_telemetry_url_does_not_interrupt_business():
    settings = SimpleNamespace(langfuse_url="https://[invalid", langfuse_public_key="test",
                               langfuse_secret_key="test")
    trace = Trace(settings, uuid4().hex)
    with trace.step("chat.tool", intent="job_progress"):
        pass
    assert trace.flush() is False
