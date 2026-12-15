"""LLM usage ledger, cost accounting and the site-wide budget breaker."""

from __future__ import annotations

from types import SimpleNamespace
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from vidnote.adapters.db import UserRepository, WorkspaceRepository, create_schema, make_postgres_engine
from vidnote.adapters.db.core import usage_ledger
from vidnote.auth import AuthService, AuthSettings
from vidnote.nlp.client import _record_usage
from vidnote.usage import GlobalBudgetExceeded, UsageLedgerService, UsagePolicy
from vidnote.web import create_app

ORIGIN = "http://127.0.0.1:8001"
SECRET = "usage-secret-key-0123456789-abcdefghij"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40


@pytest.fixture
def space(tmp_path, monkeypatch):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run usage ledger tests")
    monkeypatch.setenv("VIDNOTE_QUOTA_ENABLED", "1")
    monkeypatch.setenv("VIDNOTE_QUOTA_MONTHLY_MINUTES", "120")
    monkeypatch.setenv("VIDNOTE_GLOBAL_BUDGET_MICROUNITS", "1000000")
    name = "usage_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(email="usage-owner@example.invalid", password_hash="!")
        bootstrap = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="bootstrap")
        service = AuthService(engine, AuthSettings(secret_key=SECRET, dev_tokens=True))
        app = create_app(engine, workspace_id=bootstrap["id"], media_root=tmp_path,
                         cleanup_interval=0, hosted_auth=service)
        client = TestClient(app, base_url=ORIGIN)
        code = service.create_invite()
        email = f"usage-{uuid4().hex[:6]}@example.com"
        assert client.post("/api/auth/register",
                           json={"invite_code": code, "email": email, "password": "correct-horse-1"},
                           headers={"Origin": ORIGIN}).status_code == 201
        assert client.post("/api/auth/login",
                           json={"email": email, "password": "correct-horse-1"},
                           headers={"Origin": ORIGIN}).status_code == 200
        session = client.get("/api/session").json()
        yield {"client": client, "engine": engine, "workspace_id": session["workspace"]["id"],
               "tmp": tmp_path}
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def headers(client):
    csrf = client.get("/api/session").json()["csrf_token"]
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def upload(space):
    return space["client"].post(
        "/api/uploads",
        content=VIDEO,
        headers={**headers(space["client"]), "Content-Type": "video/mp4",
                 "X-File-Extension": "mp4", "Idempotency-Key": str(uuid4())},
    )


def make_job(space):
    response = upload(space)
    assert response.status_code == 202, response.text
    return response.json()["id"]


def test_record_llm_call_appends_settled_ledger_row(space):
    service = UsageLedgerService(space["engine"])
    job_id = make_job(space)
    service.record_llm(
        workspace_id=space["workspace_id"], job_id=job_id,
        provider="https://api.deepseek.com/v1", model="deepseek-flash", purpose="video",
        record={"prompt_tokens": 1000, "cache_hit_tokens": 200,
                "completion_tokens": 500, "cost_microunits": 5600},
    )
    with space["engine"].connect() as conn:
        row = conn.execute(
            select(usage_ledger).where(usage_ledger.c.usage_kind == "llm")
        ).mappings().one()
    assert row["usage_kind"] == "llm"
    assert row["state"] == "settled"
    assert row["input_tokens"] == 1000
    assert row["cached_tokens"] == 200
    assert row["output_tokens"] == 500
    assert row["amount_microunits"] == 5600

    summary = service.summary(workspace_id=space["workspace_id"])
    assert summary["llm_calls"] == 1
    assert summary["input_tokens"] == 1000
    assert summary["cost_microunits"] == 5600
    assert service.global_spend() == 5600


def test_global_budget_breaker_blocks_new_uploads(space):
    service = UsageLedgerService(space["engine"], UsagePolicy(global_budget_microunits=1000))
    job_id = make_job(space)
    service.record_llm(
        workspace_id=space["workspace_id"], job_id=job_id, provider="p", model="m",
        purpose="video", record={"prompt_tokens": 10, "completion_tokens": 5,
                                  "cost_microunits": 1_000_000},
    )
    assert service.budget_exceeded() is True
    with pytest.raises(GlobalBudgetExceeded):
        service.ensure_budget()

    blocked = upload(space)
    assert blocked.status_code == 429, blocked.text
    assert blocked.json()["error"]["code"] == "GLOBAL_BUDGET_EXHAUSTED"


def test_usage_endpoint_reports_media_and_llm_totals(space):
    service = UsageLedgerService(space["engine"], UsagePolicy(global_budget_microunits=1000000))
    job_id = make_job(space)
    service.record_llm(
        workspace_id=space["workspace_id"], job_id=job_id, provider="p", model="m",
        purpose="video", record={"prompt_tokens": 10, "completion_tokens": 5, "cost_microunits": 42},
    )
    payload = space["client"].get("/api/usage").json()
    assert payload["limit_minutes"] == 120
    assert payload["llm"]["llm_calls"] == 1
    assert payload["llm"]["cost_microunits"] == 42
    assert payload["global_budget_microunits"] == 1000000
    assert payload["global_spent_microunits"] == 42


def test_client_usage_sink_receives_cost_and_keeps_jsonl(space):
    cfg = SimpleNamespace(
        paths=SimpleNamespace(cache=space["tmp"]),
        llm_price_hit=0.0, llm_price_in=0.0, llm_price_out=0.0,
    )
    usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=500, prompt_cache_hit_tokens=200)
    captured: list[dict] = []
    _record_usage(cfg, "deepseek-flash", usage, "video", captured.append)

    assert captured and captured[0]["prompt_tokens"] == 1000
    assert captured[0]["cost_microunits"] > 0
    assert (space["tmp"] / "llm_usage.jsonl").exists()
