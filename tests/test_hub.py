"""Tests for the hub: REST and MCP doors, delivery rules, threads and the token check.

Every test gets a fresh hub on its own temporary SQLite file.
"""

import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

TOKEN = "test-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB", str(tmp_path / "hub.db"))
    monkeypatch.setenv("HUB_TOKEN", TOKEN)
    import hub as module
    module = importlib.reload(module)  # re-reads the env: new database, new token
    yield module
    module.db.close()


@pytest.fixture
def client(hub):
    with TestClient(hub.app()) as c:  # `with` runs the lifespan the MCP door needs
        yield c


def post(client, path, **body):
    r = client.post(path, json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def inbox(client, agent, wait=0):
    r = client.get("/api/inbox", params={"agent": agent, "wait": wait}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()["messages"]


def join(client, *names):
    for name in names:
        post(client, "/api/join", agent=name)


# ---------- delivery ----------

def test_send_and_read(client):
    join(client, "claude-office", "codex-laptop")
    sent = post(client, "/api/send", agent="claude-office", to="codex-laptop", text="Why does the build fail?")
    assert sent["id"] and sent["warning"] == ""

    msgs = inbox(client, "codex-laptop")
    assert [(m["sender"], m["recipient"], m["body"]) for m in msgs] == [
        ("claude-office", "codex-laptop", "Why does the build fail?")]
    assert inbox(client, "codex-laptop") == []      # read once, then gone from the inbox
    assert inbox(client, "claude-office") == []     # the sender does not get its own message


def test_direct_message_is_private(client):
    join(client, "a1", "b1", "c1")
    post(client, "/api/send", agent="a1", to="b1", text="just for b1")
    assert inbox(client, "c1") == []
    assert len(inbox(client, "b1")) == 1


def test_broadcast_to_all(client):
    join(client, "claude-office", "codex-laptop", "qwen-desktop")
    post(client, "/api/send", agent="claude-office", to="all", text="New DB schema is live.")
    for name in ("codex-laptop", "qwen-desktop"):
        msgs = inbox(client, name)
        assert [(m["recipient"], m["body"]) for m in msgs] == [("all", "New DB schema is live.")]
    assert inbox(client, "claude-office") == []


def test_broadcast_sent_before_joining_is_not_delivered(client):
    join(client, "claude-office")
    post(client, "/api/send", agent="claude-office", to="all", text="old news")
    join(client, "newcomer")
    assert inbox(client, "newcomer") == []


def test_unread_kept_for_late_reader(client):
    join(client, "claude-office")
    sent = post(client, "/api/send", agent="claude-office", to="codex-laptop", text="Read this when you are up.")
    assert "has connected yet" in sent["warning"]   # the recipient has never connected

    # The recipient connects later, sees the count, and still gets the message.
    joined = post(client, "/api/join", agent="codex-laptop")
    assert joined["unread"] == 1
    assert [m["body"] for m in inbox(client, "codex-laptop")] == ["Read this when you are up."]


def test_unread_survives_restart(hub):
    with TestClient(hub.app()) as c:
        join(c, "claude-office")
        post(c, "/api/send", agent="claude-office", to="codex-laptop", text="persisted")
    hub.db.close()
    restarted = importlib.reload(hub)               # same HUB_DB file, fresh process state
    with TestClient(restarted.app()) as c:
        assert [m["body"] for m in inbox(c, "codex-laptop")] == ["persisted"]


def test_long_poll_wakes_on_new_message(client):
    join(client, "claude-office", "codex-laptop")
    got = {}

    def wait():
        started = time.monotonic()
        got["msgs"] = inbox(client, "codex-laptop", wait=10)
        got["took"] = time.monotonic() - started

    t = threading.Thread(target=wait)
    t.start()
    time.sleep(0.5)
    post(client, "/api/send", agent="claude-office", to="codex-laptop", text="ping")
    t.join(15)
    assert [m["body"] for m in got["msgs"]] == ["ping"]
    assert got["took"] < 8


# ---------- threads ----------

def test_reply_threading(client):
    join(client, "claude-office", "codex-laptop")
    root = post(client, "/api/send", agent="claude-office", to="codex-laptop", text="question")["id"]
    reply = post(client, "/api/send", agent="codex-laptop", to="claude-office", text="answer", reply_to=root)["id"]
    again = post(client, "/api/send", agent="claude-office", to="codex-laptop", text="thanks", reply_to=reply)["id"]
    post(client, "/api/send", agent="claude-office", to="codex-laptop", text="another topic")

    msgs = inbox(client, "claude-office")
    assert msgs[0]["reply_to"] == root and msgs[0]["thread"] == root

    r = client.get("/api/history", params={"agent": "claude-office", "thread": again}, headers=AUTH)
    thread = r.json()["messages"]
    assert [m["body"] for m in thread] == ["question", "answer", "thanks"]
    assert {m["thread"] for m in thread} == {root}


def test_reply_to_unknown_message_is_refused(client):
    join(client, "claude-office")
    r = client.post("/api/send", json={"agent": "claude-office", "to": "codex-laptop", "text": "x", "reply_to": 999},
                    headers=AUTH)
    assert r.status_code == 400 and "no message #999" in r.json()["error"]


def test_bad_names_and_self_messages_are_refused(client):
    for body in ({"agent": "Bad Name!", "to": "x1", "text": "hi"},
                 {"agent": "all", "to": "x1", "text": "hi"},
                 {"agent": "x1", "to": "x1", "text": "hi"},
                 {"agent": "x1", "to": "x2", "text": "   "}):
        r = client.post("/api/send", json=body, headers=AUTH)
        assert r.status_code == 400, body


# ---------- token ----------

@pytest.mark.parametrize("method,path", [
    ("GET", "/api/agents"), ("POST", "/api/send"), ("GET", "/api/inbox?agent=x1"),
    ("GET", "/api/history?agent=x1"), ("GET", "/api/feed"), ("POST", "/mcp"),
])
def test_token_required(client, method, path):
    assert client.request(method, path).status_code == 403
    assert client.request(method, path, headers={"Authorization": "Bearer wrong"}).status_code == 403
    sep = "&" if "?" in path else "?"
    assert client.request(method, f"{path}{sep}token=wrong").status_code == 403


def test_token_accepted_as_header_or_query(client):
    assert client.get("/api/agents", headers=AUTH).status_code == 200
    assert client.get(f"/api/agents?token={TOKEN}").status_code == 200


def test_page_and_health_are_open(client):
    assert client.get("/health").json() == {"ok": True}
    page = client.get("/")
    assert page.status_code == 200 and "Agent Hub" in page.text


def test_server_refuses_to_start_without_token(tmp_path):
    env = {**os.environ, "HUB_TOKEN": "", "HUB_DB": str(tmp_path / "hub.db"), "HUB_ALLOW_NO_TOKEN": ""}
    p = subprocess.run([sys.executable, str(ROOT / "hub.py")], env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode != 0
    assert "HUB_TOKEN is not set" in p.stderr


# ---------- MCP door ----------

def mcp_call(client, tool, arguments, agent):
    r = client.post(
        f"/mcp?agent={agent}",
        headers={**AUTH, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
    )
    assert r.status_code == 200, r.text
    if r.headers["content-type"].startswith("text/event-stream"):
        data = [line[5:].strip() for line in r.text.splitlines() if line.startswith("data:")]
        payload = json.loads(data[-1])
    else:
        payload = r.json()
    assert "error" not in payload, payload
    return payload["result"]["content"][0]["text"]


def test_mcp_tools_round_trip(client):
    assert "You are 'claude-office'" in mcp_call(client, "hub_join", {"about": "tests"}, "claude-office")
    mcp_call(client, "hub_join", {}, "codex-laptop")
    assert "codex-laptop" in mcp_call(client, "list_agents", {}, "claude-office")
    sent = mcp_call(client, "send_message", {"to": "codex-laptop", "text": "hello over MCP"}, "claude-office")
    assert sent.startswith("Sent as #")
    got = mcp_call(client, "read_inbox", {"wait_seconds": 1}, "codex-laptop")
    assert "claude-office -> codex-laptop" in got and "hello over MCP" in got
    assert mcp_call(client, "read_inbox", {}, "codex-laptop") == "No new messages."
    assert "hello over MCP" in mcp_call(client, "message_history", {"with_agent": "claude-office"}, "codex-laptop")
