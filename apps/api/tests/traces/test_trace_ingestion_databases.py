"""Ingestion and tag search on SQLite with foreign keys on, and on PostgreSQL, which the other tests do not use."""
import json

import pytest
from sqlalchemy.orm import Query

import test_phase2_tracing as tracing
from app import models as m
from app.domain.evaluators.registry import REGISTRY
from retention_helpers import headers, retention_env  # noqa: F401

one_or_none = Query.one_or_none


def send(env, name, change):
    if not hasattr(env, "key"):
        env.key = env.client.post("/v1/projects/p1/api-keys", headers=headers("owner"), json={
            "name": "ingest", "environment": "prod", "scopes": ["ingest", "read"]}).json()["key"]
    payload = tracing._trace_payload(name)
    change(payload["traces"][0])
    return env.client.post("/v1/traces", content=json.dumps(payload), headers={"X-EvalOps-Key": env.key, "content-type": "application/json"}).json()


def ingest(env, name, change):
    body = send(env, name, change)
    assert body["errors"] == []
    return body["results"][0]["trace_id"]


def test_events_and_child_spans_may_come_before_their_parent(retention_env):
    def child_first(trace):
        parent = trace["spans"][0]
        assert parent["events"]
        trace["spans"] = [{**parent, "client_span_id": "child", "parent_client_span_id": parent["client_span_id"],
                           "fallback_from_client_span_id": parent["client_span_id"]}, parent]

    trace_id = ingest(retention_env, "child-first", child_first)
    spans = retention_env.client.get(f"/v1/traces/{trace_id}", headers=headers("owner")).json()["spans"]
    child, parent = sorted(spans, key=lambda span: span["parent_span_id"] is None)
    assert child["parent_span_id"] == child["fallback_from_span_id"] == parent["id"]
    assert len(child["events"]) == len(parent["events"]) > 0


def test_one_unreadable_tag_does_not_stop_the_search(retention_env):
    # The last two only look like escapes: a backslash typed by a person, then plain text.
    expected = {value: ingest(retention_env, f"tag-{index}", lambda trace: trace.update(tags={"team": value}))
                for index, value in enumerate(["x", "ação", "oi 😀", "\\" + "u0000", "\\" + "ud83d"])}
    ingest(retention_env, "nul", lambda trace: trace.update(tags={"team": "\\" + "a\x00b"}))
    with retention_env.factory() as db:  # saved before requests were cleaned
        db.get(m.Trace, ingest(retention_env, "old", lambda trace: None)).tags = {"team": "\ud83d\ud83d😀\ude00", "x": "\ude00"}
        db.commit()
    for value, trace_id in expected.items():
        found = retention_env.client.get("/v1/traces", params={"project_id": "p1", "tag": f"team:{value}"}, headers=headers("owner"))
        assert (found.status_code, [row["id"] for row in found.json()["data"]]) == (200, [trace_id]), value


@pytest.mark.parametrize("field, limit, change", [
    ("trace name", 255, lambda trace, text: trace.update(name=text)),
    ("trace user_ref", 255, lambda trace, text: trace.update(user_ref=text)),
    ("span model", 128, lambda trace, text: trace["spans"][0].update(model=text)),
    ("event type", 64, lambda trace, text: trace["spans"][0]["events"][0].update(type=text)),
])
def test_a_long_text_is_refused_by_name(retention_env, field, limit, change):
    ingest(retention_env, "fits", lambda trace: change(trace, "ç" * limit))
    errors = send(retention_env, "long", lambda trace: change(trace, "ç" * (limit + 1)))["errors"]
    assert [error["message"] for error in errors] == [f"{field} is longer than {limit} characters"]


def test_spaces_that_postgresql_cuts_do_not_lose_the_trace(retention_env):
    ingest(retention_env, "spaces", lambda trace: trace.update(name="ç" * 255 + "  "))


def test_a_long_rubric_name_does_not_lose_a_paid_run(retention_env, monkeypatch):
    with retention_env.factory() as db:
        db.get(m.Rubric, "r-p1").slug = "s" * 255
        db.commit()
    trace_id = ingest(retention_env, "judged", lambda trace: None)

    def broken(*_, **__):
        raise RuntimeError("judge down")

    monkeypatch.setitem(REGISTRY, "length_bounds", broken)
    body = {"trace_id": trace_id, "rubric_id": "r-p1"}
    run = retention_env.client.post("/v1/evaluations/run", headers=headers("owner"), json={**body, "triggered_by": "t" * 33})
    assert run.status_code == 422  # before the judge is called
    run = retention_env.client.post("/v1/evaluations/run", headers=headers("owner"), json=body)
    assert run.status_code < 300, run.text
    with retention_env.factory() as db:
        assert len(db.query(m.Notification.title).filter(m.Notification.title.contains("ssss")).scalar()) == 255


def test_a_name_that_lost_the_race_is_a_conflict(retention_env, monkeypatch):
    path, body = "/v1/projects/p1/datasets", {"slug": "same"}
    monkeypatch.setattr(Query, "one_or_none", lambda query: None if query.column_descriptions[0]["type"] is m.Dataset else one_or_none(query))
    answers = [retention_env.client.post(path, headers=headers("owner"), json=body) for _ in range(2)]
    assert [answer.status_code for answer in answers] == [201, 409]
    assert answers[1].json() == {"detail": "resource_conflict"}
