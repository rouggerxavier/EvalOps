"""Ingestion and tag search on SQLite with foreign keys on, and on PostgreSQL, which the other tests do not use."""
import json

import test_phase2_tracing as tracing
from app import models as m
from retention_helpers import headers, retention_env  # noqa: F401


def ingest(env, name, change):
    if not hasattr(env, "key"):
        env.key = env.client.post("/v1/projects/p1/api-keys", headers=headers("owner"), json={
            "name": "ingest", "environment": "prod", "scopes": ["ingest", "read"]}).json()["key"]
    payload = tracing._trace_payload(name)
    change(payload["traces"][0])
    body = env.client.post("/v1/traces", content=json.dumps(payload), headers={"X-EvalOps-Key": env.key, "content-type": "application/json"}).json()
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
