"""Build a real ASGI disconnect on an isolated synthetic chat session."""
import asyncio
import json
from threading import Event

from backend.app.modules import chat


def test_chat_disconnect_keeps_worker_result_for_history(client, headers, monkeypatch):
    hr = headers["hr"]
    base = "/api/v1/chat/sessions"
    session = client.post(base, headers=hr, json={}).json()
    uri = f"{base}/{session['id']}"
    body = json.dumps({"client_id": "sse-interrupted", "query": "Show the interview workflow"}).encode()
    continue_work = Event()

    def route(settings, trace, name, schema, instructions, data, *, tool):
        assert continue_work.wait(timeout=4)
        return schema(intent="unsupported", rewritten_query=data["query"])

    monkeypatch.setattr(chat, "invoke", route)
    app = client.app

    async def interrupted_stream():
        disconnected = asyncio.Event()
        saw_meta = False
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal saw_meta
            if b"event: meta" in message.get("body", b""):
                saw_meta = True
                disconnected.set()

        path = uri + "/stream"
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
                 "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
                 "root_path": "", "server": ("testserver", 80), "client": ("test", 1234),
                 "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                             (b"authorization", hr["Authorization"].encode())]}
        try:
            await asyncio.wait_for(app(scope, receive, send), timeout=3)
            assert saw_meta and app.state.chat_tasks
        finally:
            continue_work.set()
        await asyncio.wait_for(asyncio.gather(*tuple(app.state.chat_tasks)), timeout=4)

    asyncio.run(interrupted_stream())
    history = client.get(uri + "/messages", headers=hr).json()
    assert len(history) == 1 and history[0]["status"] == "completed"
    assert history[0]["result"]["data"] == {"status": "unsupported"}
    duplicate = client.post(uri + "/stream", headers=hr, json=json.loads(body))
    assert duplicate.status_code == 409

def test_chat_scope_inheritance_is_explicit_and_current_selection_overrides_it(client, headers, monkeypatch):
    hr = headers["hr"]
    base = "/api/v1"
    jobs = [
        client.post(base + "/jobs", headers=hr, json={
            "title": f"SYNTHETIC scope {i}", "department": "Recruiting", "headcount": 1,
            "responsibilities": "Operate product listings", "required_skills": "Listing", "synthetic": True,
        }).json()["id"]
        for i in range(2)
    ]
    session = client.post(base + "/chat/sessions", headers=hr, json={}).json()
    path = base + "/chat/sessions/" + session["id"]
    observed = []

    def route(settings, trace, name, schema, instructions, data, *, tool):
        observed.append((data["scope_selected"]["job"], list(data["recent_user_queries"])))
        return schema(intent="job_progress", rewritten_query="selected job progress")

    monkeypatch.setattr(chat, "invoke", route)
    turns = [
        {"query": "First job", "job_id": jobs[0]},
        {"query": "And the next stage?", "inherit_scope": True},
        {"query": "Switch jobs", "inherit_scope": True, "job_id": jobs[1]},
        {"query": "Clear the selected scope"},
    ]
    for i, turn in enumerate(turns):
        response = client.post(path + "/stream", headers=hr, json={"client_id": f"scope-{i}", **turn})
        assert response.status_code == 200 and "event: done" in response.text, response.text

    history = client.get(path + "/messages", headers=hr).json()
    data = [row["result"]["data"] for row in history]
    assert [item.get("job_id") for item in data] == [jobs[0], jobs[0], jobs[1], None]
    assert data[-1] == {"status": "choose_scope"}
    assert observed[1] == (True, ["First job"])
    assert observed[-1] == (False, [turn["query"] for turn in turns[:3]])
