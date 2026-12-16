"""Half an emoji, the usual result of cutting a model answer at a token limit, must never break a route."""
import json

import pytest
from fastapi.testclient import TestClient
from psycopg import DataError as PsycopgDataError
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session

import test_phase2_tracing as tracing
from app import models as m
from app.broken_unicode import replace_lone_surrogates
from app.db import SessionLocal
from app.domain.services.export_service import _serialize_trace
from app.main import app

client = TestClient(app, raise_server_exceptions=False)
HALF = "oi \ud83d fim"
MARKED = "oi \ufffd fim"


def send(path, body, **headers):
    # json.dumps writes the half emoji as an escape, which is how SDKs send it; httpx alone would refuse it.
    return client.post(path, content=json.dumps(body), headers={"content-type": "application/json", **headers})


@pytest.mark.parametrize("raw, expected", [
    (rb'"\ud83d\ude00"', rb'"\ud83d\ude00"'),  # a whole emoji
    (rb'"\ud83d"', rb'"\ufffd"'),
    (rb'"\uDE00\uD83D"', rb'"\ufffd\ufffd"'),  # the two halves swapped
    (rb'"\ud83d\ud83d\ude00"', rb'"\ufffd\ud83d\ude00"'),
    (rb'"\\ud83d"', rb'"\\ud83d"'),  # an escaped backslash, then plain text
    (rb'"\\\ud83d"', rb'"\\\ufffd"'),
    (rb'"\ud8"', rb'"\ud8"'),  # malformed JSON stays malformed
    (b'"\xed\xa0\xbd"', b'"\xef\xbf\xbd"'),  # the same half as raw bytes
    ("\"ação 😀 \ud7ff\"".encode(), "\"ação 😀 \ud7ff\"".encode()),
])
def test_only_lone_surrogates_change(raw, expected):
    assert replace_lone_surrogates(raw) == expected
    assert len(expected) == len(raw)


def test_auth_answers_instead_of_failing():
    account = {"email": "half@example.com", "password": "Senha-forte-123"}
    created = send("/v1/auth/register", {**account, "name": HALF})
    assert (created.status_code, created.json()["user"]["name"]) == (201, MARKED)
    assert send("/v1/auth/login", {**account, "password": HALF}).status_code == 401
    assert send("/v1/auth/login", {**account, "email": HALF}).status_code == 422  # not an address
    assert send("/v1/auth/login", {**account, "password": {"x": HALF}}).status_code == 422


def test_trace_with_a_cut_answer_is_kept_and_readable():
    headers, _, key = tracing._bootstrap_project_and_key(client)
    payload = tracing._trace_payload("cut")
    payload["traces"][0]["name"] = HALF
    payload["traces"][0]["spans"][0]["messages_out"][0]["content"] = HALF
    ingested = send("/v1/traces", payload, **{"X-EvalOps-Key": key}).json()
    assert ingested["errors"] == []
    detail = client.get(f"/v1/traces/{ingested['results'][0]['trace_id']}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["trace"]["name"] == MARKED
    assert detail.json()["spans"][0]["messages_out"][0]["content"] == MARKED


def test_trace_stored_before_the_fix_opens_and_exports():
    headers, _, key = tracing._bootstrap_project_and_key(client)
    trace_id = send("/v1/traces", tracing._trace_payload("old"), **{"X-EvalOps-Key": key}).json()["results"][0]["trace_id"]
    with SessionLocal() as db:
        db.query(m.Span).filter_by(trace_id=trace_id).one().messages_out = [{"role": "assistant", "content": HALF}]
        db.commit()
    detail = client.get(f"/v1/traces/{trace_id}", headers=headers)
    assert (detail.status_code, detail.json()["spans"][0]["messages_out"][0]["content"]) == (200, MARKED)
    with SessionLocal() as db:
        json.dumps(_serialize_trace(db, db.get(m.Trace, trace_id)), ensure_ascii=False).encode()


@pytest.mark.parametrize("message, status", [
    ("PostgreSQL text fields cannot contain NUL (0x00) bytes", 422),
    ("numeric field overflow", 500),
])
def test_only_nul_becomes_invalid_text(monkeypatch, message, status):
    def refuse(*_, **__):
        raise DataError("SELECT 1", {}, PsycopgDataError(message))

    monkeypatch.setattr(Session, "query", refuse)
    response = send("/v1/auth/login", {"email": "a@example.com", "password": "x"})
    assert response.status_code == status
    assert status == 500 or response.json() == {"detail": "invalid_text"}
