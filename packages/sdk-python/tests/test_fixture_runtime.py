"""Fixture runtime against an in-memory lease protocol: no API, provider or container."""
import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from evalops import cli, fixture_runtime as runtime

time_sleep = time.sleep
EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "fixture-runner" / "two-turn.json"


def http_error(status):
    request = httpx.Request("POST", "http://api.test")
    return httpx.HTTPStatusError("refused", request=request, response=httpx.Response(status, request=request))


class Server:
    """Keeps the lease protocol rules that matter to the runner."""

    def __init__(self, fixture_path, **limits):
        digest = "sha256:" + hashlib.sha256(Path(fixture_path).read_bytes()).hexdigest()
        self.lease = {"execution_id": "execution_1", "attempt_id": "attempt_1", "lease_token": "lease-secret", "lease_ttl_s": 60,
                      "heartbeat_interval_s": 20, "manifest_hash": "sha256:" + "0" * 64, "manifest": {
                          "mode": "agent_behavioral", "repetitions": 1, "effects_policy": "fixtures_only",
                          "adapter": {"id": "evalops-fixture", "version": "1"}, "initial_state_digest": digest, "fixture_digests": [digest],
                          "limits": {"max_cost_usd": "1", "wall_time_s": 30, "max_tool_calls": 2, "max_tokens": 1000, "max_parallel": 1, **limits}}}
        self.reports, self.beats, self.claim_keys = [], 0, []
        self.cancel = threading.Event()
        self.heartbeat_errors, self.complete_errors, self.claim_errors = [], [], []

    def claim(self, runner_id, *, idempotency_key):
        self.claim_keys.append(idempotency_key)
        if self.claim_errors:
            raise self.claim_errors.pop(0)
        lease, self.lease = self.lease, None
        return lease

    def heartbeat(self, lease):
        self.beats += 1
        if self.heartbeat_errors:
            raise self.heartbeat_errors.pop(0)
        return {"cancel_requested": self.cancel.is_set()}

    def complete(self, lease, report):
        self.reports.append(report)
        if self.complete_errors:
            raise self.complete_errors.pop(0)
        return {"execution_id": lease["execution_id"], "attempt_id": lease["attempt_id"], "status": report["status"]}


def write(tmp_path, change=lambda fixture: None, name="fixture.json"):
    fixture = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    change(fixture)
    path = tmp_path / name
    path.write_text(json.dumps(fixture), encoding="utf-8")
    return path


def run(server, path, tmp_path, **kwargs):
    kwargs = {"isolation": "process", **kwargs}
    return runtime.run_once(server, "runner", path, tmp_path / "evidence", **kwargs)


def events(tmp_path):
    return [json.loads(line) for line in (tmp_path / "evidence" / "attempt_1.jsonl").read_text(encoding="utf-8").splitlines()]


def when(monkeypatch, expected, action):
    """Act right after the runner records an event, so a slow machine cannot act too early."""
    record = runtime._Run._record
    def recording(self, event, **fields):
        record(self, event, **fields)
        if event == expected:
            action()
    monkeypatch.setattr(runtime._Run, "_record", recording)


def test_two_turns_with_fake_tools_report_exact_cost_and_reproducible_evidence(tmp_path):
    results = []
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        server = Server(EXAMPLE)
        results.append(run(server, EXAMPLE, tmp_path / name))
        assert server.beats >= 1  # proves delivery, so the API stops re-issuing this claim
        report = server.reports[0]
        assert (report["status"], report["capture_status"]) == ("succeeded", "complete")
        assert report["cost"] == {"state": "provided", "amount_usd": "0.00537500", "measurement_source": "fixture_declared", "pricing_version": "evalops-fixture@1"}
        recorded = events(tmp_path / name)
        assert [row["event"] for row in recorded].count("model_finished") == 4
        assert [row["name"] for row in recorded if row["event"] == "tool_finished"] == ["catalog.price", "order.reserve"]
        assert recorded[-1]["event"] == "report_accepted"
        assert "lease-secret" not in (tmp_path / name / "evidence" / "attempt_1.jsonl").read_text(encoding="utf-8")
    assert results[0]["evidence_digest"] == results[1]["evidence_digest"]
    assert results[0]["evidence_digest"] in server.reports[0]["exit_reason"]
    assert "isolation=process" in server.reports[0]["exit_reason"]


def test_idle_queue_returns_none_and_creates_no_evidence(tmp_path):
    server = Server(EXAMPLE)
    server.lease = None
    assert run(server, EXAMPLE, tmp_path) is None
    assert list((tmp_path / "evidence").iterdir()) == []


def test_lost_claim_response_is_retried_with_the_same_key_and_new_runs_use_new_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.time, "sleep", lambda _: None)
    server = Server(EXAMPLE)
    server.claim_errors = [httpx.ReadTimeout("lost")]
    assert run(server, EXAMPLE, tmp_path)["status"] == "succeeded"
    assert run(server, EXAMPLE, tmp_path) is None
    assert server.claim_keys[0] == server.claim_keys[1] != server.claim_keys[2]


def test_api_outage_during_claim_does_not_consume_the_wall_time(tmp_path, monkeypatch):
    server = Server(EXAMPLE, wall_time_s=2)
    server.claim_errors = [httpx.ConnectError("down")] * 2
    monkeypatch.setattr(runtime.time, "sleep", lambda _: time_sleep(1.2))
    assert run(server, EXAMPLE, tmp_path)["status"] == "succeeded"


@pytest.mark.parametrize("limits,heartbeats,status", [
    ({"wall_time_s": 50}, [], "timed_out"),
    ({"wall_time_s": 3600}, [httpx.ConnectError("down")] * 1000, "uncertain"),
])
def test_claim_whose_answer_was_lost_counts_the_time_from_its_first_delivery(tmp_path, monkeypatch, limits, heartbeats, status):
    """The API may have granted the lease on the attempt that timed out."""
    now, waited, started = runtime._now, [], time.monotonic()
    monkeypatch.setattr(runtime, "_now", lambda: now() + sum(waited))
    monkeypatch.setattr(runtime.time, "sleep", lambda _: waited.append(100))
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    server = Server(EXAMPLE, **limits)
    server.claim_errors, server.heartbeat_errors = [httpx.ReadTimeout("lost")], heartbeats
    server.complete_errors = [http_error(409)]
    assert run(server, EXAMPLE, tmp_path, heartbeat_s=0.1)["status"] == status
    assert time.monotonic() - started < 30


@pytest.mark.parametrize("change,limits,reason,cost", [
    (None, {"max_cost_usd": "0.00200000"}, "policy:max_cost_usd", "0.00150000"),
    (None, {"max_tokens": 150}, "policy:max_tokens", "0.00150000"),
    (None, {"max_tool_calls": 1}, "policy:max_tool_calls", "0.00425000"),
    (lambda f: f["tools"].pop(0), {}, "data:fixture_missing", "0.00150000"),
    (lambda f: f["model"].pop(), {}, "data:fixture_model_exhausted", "0.00425000"),
])
def test_limits_and_missing_fixtures_stop_before_the_next_effect(tmp_path, change, limits, reason, cost):
    path = write(tmp_path, change or (lambda fixture: None))
    server = Server(path, **limits)
    assert run(server, path, tmp_path)["status"] == "failed"
    assert server.reports[0]["exit_reason"].startswith(reason)
    assert server.reports[0]["cost"]["amount_usd"] == cost


@pytest.mark.parametrize("change", [
    {"adapter": {"id": "other", "version": "1"}}, {"mode": "application_adapter"}, {"repetitions": 2},
    {"fixture_digests": ["sha256:" + "1" * 64]}, {"initial_state_digest": "sha256:" + "1" * 64},
])
def test_unsealed_manifest_fails_with_known_zero_and_never_starts_the_harness(tmp_path, change, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    server = Server(EXAMPLE)
    server.lease["manifest"].update(copy.deepcopy(change))
    assert run(server, EXAMPLE, tmp_path)["status"] == "failed"
    assert server.reports[0]["cost"]["amount_usd"] == "0.00000000"


@pytest.mark.parametrize("change", [
    lambda f: f["tools"][0].update(effect="external_write"), lambda f: f["model"][0].update(cost_usd="0.000000001"),
    lambda f: f["model"][0].update(cost_usd="NaN"), lambda f: f["model"][0].update(cost_usd="1E+40"), lambda f: f["model"][0].update(cost_usd="-1"), lambda f: f["model"][0].update(tokens=-1),
    lambda f: f["model"][0].update(text="both"), lambda f: f["model"][0].pop("cost_usd"), lambda f: f["tools"].append(f["tools"][0]),
    lambda f: f.update(turns=[]), lambda f: f.update(schema_version=2), lambda f: f["tools"][0].update(delay_ms="1"),
    lambda f: f.update(turns="two"), lambda f: f["tools"][0].update(name=1), lambda f: f["tools"][0].update(delay_ms=86_400_001), lambda f: f["model"][0].update(delay_ms=10 ** 400),
    lambda f: f["model"][-1].update(text=None), lambda f: f["model"][-1].update(text={"a": 1}), lambda f: f["model"][0]["tool"].update(name=1), lambda f: f.update(initial_state="x" * 300_000),
    lambda f: f["turns"].append("\ud800"), lambda f: f.update(initial_state="\ud800"), lambda f: f["tools"][1].update(result={"\ud800": 1}), lambda f: f["model"][-1].update(text="\ud800"),
])
def test_invalid_fixture_is_refused_before_claiming(tmp_path, change):
    path = write(tmp_path, change)
    server = Server(path)
    with pytest.raises(ValueError):
        run(server, path, tmp_path)
    assert server.claim_keys == []


@pytest.mark.parametrize("content", [b"\xff", b"[" * 200_000, b"{}", b"[]"])
def test_unreadable_fixture_is_refused_before_claiming(tmp_path, content):
    path = tmp_path / "fixture.json"
    path.write_bytes(content)
    server = Server(path)
    with pytest.raises(ValueError):
        run(server, path, tmp_path)
    assert server.claim_keys == []


def test_cancel_during_a_tool_kills_the_harness_before_the_ack(tmp_path, monkeypatch):
    path = write(tmp_path, lambda f: f["tools"][0].update(delay_ms=60_000))
    server = Server(path)
    children = []
    original = runtime.subprocess.Popen
    class Popen(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            children.append(self)
    complete = server.complete
    def acknowledged(lease, report):
        assert children[0].poll() is not None  # isolation ended first
        return complete(lease, report)
    server.complete = acknowledged
    runtime.subprocess.Popen, started = Popen, time.monotonic()
    try:
        when(monkeypatch, "tool_started", server.cancel.set)
        result = run(server, path, tmp_path, heartbeat_s=0.1)
    finally:
        runtime.subprocess.Popen = original
    assert time.monotonic() - started < 15
    assert result["status"] == "cancelled" and len(server.reports) == 1
    assert server.reports[0]["cost"]["amount_usd"] == "0.00150000"
    assert [row["event"] for row in events(tmp_path)].count("model_started") == 1
    assert "tool_finished" not in [row["event"] for row in events(tmp_path)]


def test_cancel_during_a_model_call_reports_unknown_cost_instead_of_zero(tmp_path, monkeypatch):
    path = write(tmp_path, lambda f: f["model"][0].update(delay_ms=60_000))
    server = Server(path)
    when(monkeypatch, "model_started", server.cancel.set)
    assert run(server, path, tmp_path, heartbeat_s=0.1)["status"] == "cancelled"
    assert server.reports[0]["cost"] == {"state": "unknown"}


def test_harness_killed_during_a_tool_still_reports_the_known_cost(tmp_path, monkeypatch):
    path = write(tmp_path, lambda f: f["tools"][0].update(delay_ms=400))
    original, children = runtime.subprocess.Popen, []
    def spawn(*args, **kwargs):
        children.append(original(*args, **kwargs))
        return children[0]
    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    def kill():
        children[0].kill()  # the reply is written to a pipe nobody reads
        children[0].wait()
    when(monkeypatch, "tool_started", kill)
    server = Server(path)
    assert run(server, path, tmp_path)["status"] == "failed"
    assert server.reports[0]["exit_reason"].startswith("infra:harness_exited")
    assert server.reports[0]["cost"]["amount_usd"] == "0.00150000"


def test_unwritable_evidence_directory_is_refused_before_claiming(tmp_path):
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence").chmod(0o500)
    server = Server(EXAMPLE)
    try:
        if os.access(tmp_path / "evidence", os.W_OK):
            pytest.skip("running as a user that ignores permissions")
        with pytest.raises(OSError):
            run(server, EXAMPLE, tmp_path)
    finally:
        (tmp_path / "evidence").chmod(0o700)
    assert server.claim_keys == []


def test_publication_is_retried_until_the_lease_ends(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(runtime.time, "sleep", waits.append)
    server = Server(EXAMPLE)
    server.complete_errors = [httpx.ConnectError("restarting")] * 8
    assert run(server, EXAMPLE, tmp_path)["accepted"] is True
    assert len(server.reports) == 9 and max(waits) <= 5
    server = Server(EXAMPLE)
    server.lease.update(attempt_id="attempt_2", lease_ttl_s=2)
    server.complete_errors = [httpx.ConnectError("down")] * 1000
    monkeypatch.setattr(runtime.time, "sleep", lambda seconds: time_sleep(0.05))
    with pytest.raises(httpx.ConnectError):
        run(server, EXAMPLE, tmp_path)


def test_unreported_charge_blocks_the_next_paid_call(tmp_path):
    path = write(tmp_path, lambda f: f["model"][0].update(cost_usd=None))
    server = Server(path)
    assert run(server, path, tmp_path)["status"] == "uncertain"
    assert server.reports[0]["cost"] == {"state": "unknown"} and server.reports[0]["capture_status"] == "uncertain"
    assert [row["event"] for row in events(tmp_path)].count("model_started") == 1


def test_wall_time_kills_the_run_and_keeps_known_cost(tmp_path):
    path = write(tmp_path, lambda f: f["tools"][0].update(delay_ms=60_000))
    server = Server(path, wall_time_s=3)
    assert run(server, path, tmp_path)["status"] == "timed_out"
    assert server.reports[0]["cost"]["amount_usd"] == "0.00150000"


def test_wall_time_during_a_model_call_reports_unknown_cost(tmp_path):
    path = write(tmp_path, lambda f: f["model"][0].update(delay_ms=60_000))
    server = Server(path, wall_time_s=3)
    assert run(server, path, tmp_path)["status"] == "timed_out"
    assert server.reports[0]["cost"] == {"state": "unknown"}


@pytest.mark.parametrize("wall_time_s,lease_ttl_s,status,reason", [
    (1, 60, "timed_out", "policy:wall_time_s"), (30, 1, "uncertain", "infra:lease_lapsed"),
])
def test_unanswered_heartbeat_does_not_extend_the_limits(tmp_path, wall_time_s, lease_ttl_s, status, reason):
    path = write(tmp_path, lambda f: [step.update(delay_ms=400) for step in f["model"]])
    server = Server(path, wall_time_s=wall_time_s)
    server.lease["lease_ttl_s"] = lease_ttl_s
    answer = server.heartbeat
    def heartbeat(lease):
        if server.beats:
            time_sleep(3)  # the API accepted the connection and never answered
            raise httpx.ReadTimeout("no answer")
        return answer(lease)
    server.heartbeat = heartbeat
    assert run(server, path, tmp_path, heartbeat_s=0.1)["status"] == status
    assert server.reports[0]["exit_reason"].startswith(reason)
    assert [row["event"] for row in events(tmp_path)].count("model_started") <= 3


def test_silent_harness_is_killed_at_the_wall_time(tmp_path, monkeypatch):
    harness(monkeypatch, """print('{"type": "ready", "egress": false}', flush=True)
sys.stdin.readline()
import time; time.sleep(60)""")
    server, started = Server(EXAMPLE, wall_time_s=2), time.monotonic()
    assert run(server, EXAMPLE, tmp_path)["status"] == "timed_out"
    assert time.monotonic() - started < 30


def test_late_heartbeat_answer_renews_the_lease_only_from_its_sending(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    now, waited = runtime._now, []
    monkeypatch.setattr(runtime, "_now", lambda: now() + sum(waited))
    server = Server(EXAMPLE, wall_time_s=3600)
    answer = server.heartbeat
    def heartbeat(lease):
        waited.append(100)
        return answer(lease)
    server.heartbeat = heartbeat
    assert run(server, EXAMPLE, tmp_path)["status"] == "uncertain"


@pytest.mark.parametrize("limit_s,ended", [(10, True), (0.1, False)])
def test_report_waits_for_the_heartbeat_in_flight_only_for_a_while(tmp_path, monkeypatch, limit_s, ended):
    monkeypatch.setattr(runtime, "HEARTBEAT_JOIN_S", limit_s)
    path = write(tmp_path, lambda f: f["tools"][0].update(delay_ms=600))
    server, answered, reported, seen = Server(path), threading.Event(), threading.Event(), []
    answer, complete = server.heartbeat, server.complete
    def heartbeat(lease):
        if server.beats:
            reported.wait(2 if ended else 60)
            answered.set()
        return answer(lease)
    def reporting(lease, report):
        seen.append(answered.is_set())
        reported.set()
        return complete(lease, report)
    server.heartbeat, server.complete = heartbeat, reporting
    assert run(server, path, tmp_path, heartbeat_s=0.3)["status"] == "succeeded"
    assert seen == [ended]


def test_interrupted_runner_ends_the_harness_and_reports_before_leaving(tmp_path, monkeypatch):
    original, children = runtime.subprocess.Popen, []
    def spawn(*args, **kwargs):
        children.append(original(*args, **kwargs))
        return children[0]
    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    def interrupt():
        raise KeyboardInterrupt
    when(monkeypatch, "tool_started", interrupt)
    server = Server(EXAMPLE)
    complete = server.complete
    def acknowledged(lease, report):
        assert children[0].poll() is not None
        return complete(lease, report)
    server.complete = acknowledged
    with pytest.raises(KeyboardInterrupt):
        run(server, EXAMPLE, tmp_path)
    assert (server.reports[0]["status"], server.reports[0]["cost"]["amount_usd"]) == ("failed", "0.00150000")
    assert server.reports[0]["exit_reason"].startswith("operator:interrupted")


def test_interrupt_while_the_harness_starts_sends_no_report(tmp_path, monkeypatch):
    """Nobody holds that process yet, so its end cannot be confirmed."""
    original, children = runtime.subprocess.Popen, []
    def spawn(*args, **kwargs):
        children.append(original(*args, **kwargs))
        raise KeyboardInterrupt
    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    server = Server(EXAMPLE)
    with pytest.raises(KeyboardInterrupt):
        run(server, EXAMPLE, tmp_path)
    assert server.reports == []
    children[0].communicate()


def test_interrupt_is_not_hidden_by_an_api_that_is_down(tmp_path, monkeypatch):
    def interrupt():
        raise KeyboardInterrupt
    when(monkeypatch, "tool_started", interrupt)
    server = Server(EXAMPLE)
    server.lease["lease_ttl_s"] = 2
    server.complete_errors = [httpx.ConnectError("down")] * 1000
    with pytest.raises(KeyboardInterrupt):
        run(server, EXAMPLE, tmp_path)


def test_host_that_slept_past_the_lease_starts_no_other_call(tmp_path, monkeypatch):
    now, slept = runtime._now, []
    monkeypatch.setattr(runtime, "_now", lambda: now() + sum(slept))
    when(monkeypatch, "tool_finished", lambda: slept.append(3600))
    server = Server(EXAMPLE, wall_time_s=120)
    assert run(server, EXAMPLE, tmp_path)["status"] == "uncertain"
    assert server.reports[0]["exit_reason"].startswith("infra:lease_lapsed")
    assert [row["event"] for row in events(tmp_path)].count("model_started") == 1


@pytest.mark.skipif(not hasattr(time, "clock_gettime"), reason="needs POSIX clocks")
def test_lease_clock_counts_the_time_the_host_slept(monkeypatch):
    with_sleep = time.CLOCK_MONOTONIC if sys.platform == "darwin" else time.CLOCK_BOOTTIME
    monkeypatch.setattr(runtime.time, "clock_gettime", lambda clock: ("clock", clock))
    assert runtime._now() == ("clock", with_sleep)


@pytest.mark.parametrize("event,cost", [
    ("started", {"state": "provided", "amount_usd": "0.00000000", "measurement_source": "fixture_declared", "pricing_version": "evalops-fixture@1"}),
    ("tool_started", {"state": "provided", "amount_usd": "0.00150000", "measurement_source": "fixture_declared", "pricing_version": "evalops-fixture@1"}),
    ("model_started", {"state": "unknown"}),
])
def test_supervisor_error_is_reported_after_the_harness_ends(tmp_path, monkeypatch, event, cost):
    """A full disk, for example, must not leave the hold and the slot waiting for the lease to lapse."""
    original, children = runtime.subprocess.Popen, []
    def spawn(*args, **kwargs):
        children.append(original(*args, **kwargs))
        return children[0]
    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    fsync, write_line = runtime.os.fsync, runtime._Run._write
    def writing(self, value):
        if value["event"] == event:
            monkeypatch.setattr(runtime.os, "fsync", lambda descriptor: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        return write_line(self, value)
    monkeypatch.setattr(runtime._Run, "_write", writing)
    server = Server(EXAMPLE)
    complete = server.complete
    def acknowledged(lease, report):
        assert all(child.poll() is not None for child in children)
        monkeypatch.setattr(runtime.os, "fsync", fsync)
        return complete(lease, report)
    server.complete = acknowledged
    assert run(server, EXAMPLE, tmp_path)["status"] == "failed"
    assert server.reports[0]["exit_reason"].startswith("infra:supervisor_error error=OSError")
    assert server.reports[0]["cost"] == cost


def test_disk_that_stays_full_still_reports_and_then_tells_the_operator(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.os, "fsync", lambda descriptor: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    server = Server(EXAMPLE)
    with pytest.raises(OSError, match="No space left"):
        run(server, EXAMPLE, tmp_path)
    assert server.reports[0]["status"] == "failed"


def test_existing_evidence_is_kept_and_never_executed_again(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / "attempt_1.jsonl").write_text("previous\n", encoding="utf-8")
    server = Server(EXAMPLE)
    with pytest.raises(FileExistsError):
        run(server, EXAMPLE, tmp_path)
    assert (tmp_path / "evidence" / "attempt_1.jsonl").read_text(encoding="utf-8") == "previous\n"
    assert (server.beats, server.reports) == (0, [])


def harness(monkeypatch, source):
    monkeypatch.setattr(runtime, "harness_command", lambda isolation, name, image: [sys.executable, "-I", "-c", "import sys\n" + source])


@pytest.mark.parametrize("line", [
    "b'\\xff\\n'", "b'[' * 200_000 + b'\\n'", "b'{\"type\": \"model\", \"messages\": \"\\\\ud800\"}\\n'",
    "b'{\"type\": \"done\"}\\n'", "b'{\"type\": \"done\", \"outputs\": [\"only one\"]}\\n'", "b'{\"type\": \"done\", \"outputs\": [\"one\", null]}\\n'",
])
def test_harness_that_breaks_the_protocol_fails_with_known_cost(tmp_path, monkeypatch, line):
    harness(monkeypatch, f"""print('{{"type": "ready", "egress": false}}', flush=True)
sys.stdin.readline()
sys.stdout.buffer.write({line}); sys.stdout.flush()
sys.stdin.readline()""")
    server = Server(EXAMPLE)
    assert run(server, EXAMPLE, tmp_path)["status"] == "failed"
    assert server.reports[0]["exit_reason"].startswith("infra:harness_protocol")
    assert server.reports[0]["cost"]["amount_usd"] == "0.00000000"


def test_token_replaced_by_a_delayed_duplicate_claim_is_issued_again(tmp_path):
    """Until the first heartbeat the API answers the same claim with a new token, so a late duplicate invalidates the one in use."""
    server, tokens = Server(EXAMPLE), ["first"]
    lease = server.lease
    def claim(runner_id, *, idempotency_key):
        server.claim_keys.append(idempotency_key)
        answered = {**lease, "lease_token": tokens[-1]}
        if len(server.claim_keys) == 1:
            tokens.append("duplicate")
        return answered
    def heartbeat(held):
        if held["lease_token"] != tokens[-1]:
            raise http_error(401)
        return {"cancel_requested": False}
    server.claim, server.heartbeat = claim, heartbeat
    assert run(server, EXAMPLE, tmp_path)["status"] == "succeeded"
    assert len(server.claim_keys) == 2 and len(set(server.claim_keys)) == 1


def test_token_refused_twice_is_not_claimed_a_third_time(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    server, claims = Server(EXAMPLE), []
    server.lease["lease_ttl_s"] = 2
    lease = server.lease
    def claim(runner_id, *, idempotency_key):
        claims.append(idempotency_key)
        return lease
    server.claim, server.heartbeat_errors = claim, [http_error(401)] * 100_000
    assert run(server, EXAMPLE, tmp_path)["status"] == "uncertain"
    assert len(claims) == 2


def test_claim_answered_with_another_attempt_is_not_adopted(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    server = Server(EXAMPLE)
    leases = [server.lease, {**server.lease, "attempt_id": "attempt_2"}]
    server.claim = lambda runner_id, *, idempotency_key: leases.pop(0)
    server.heartbeat_errors = [http_error(401)]
    assert run(server, EXAMPLE, tmp_path)["status"] == "uncertain"


@pytest.mark.parametrize("second", [http_error(409), http_error(401), httpx.ConnectError("down"), None])
def test_refused_token_that_is_not_issued_again_stops_before_the_harness(tmp_path, monkeypatch, second):
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    server = Server(EXAMPLE)
    server.heartbeat_errors, server.complete_errors = [http_error(401)] * 5, [http_error(401)]
    claim = server.claim
    def refused(runner_id, *, idempotency_key):
        if server.claim_keys and second is not None:
            server.claim_errors = [second]
        return claim(runner_id, idempotency_key=idempotency_key)
    server.claim = refused
    assert run(server, EXAMPLE, tmp_path)["status"] == "uncertain"
    assert len(server.claim_keys) == 2 and server.beats == 1


def test_heartbeat_refused_during_work_stops_it_without_claiming_again(tmp_path):
    path = write(tmp_path, lambda f: f["tools"][0].update(delay_ms=60_000))
    server = Server(path)
    answer = server.heartbeat
    def heartbeat(lease):
        if server.beats:
            raise http_error(409)
        return answer(lease)
    server.heartbeat, server.complete_errors = heartbeat, [http_error(409)]
    assert run(server, path, tmp_path, heartbeat_s=0.5)["status"] == "uncertain"
    assert len(server.claim_keys) == 1


def test_refused_heartbeat_stops_work_and_leaves_late_evidence(tmp_path):
    server = Server(EXAMPLE)
    server.heartbeat_errors, server.complete_errors = [http_error(409)], [http_error(409)]
    result = run(server, EXAMPLE, tmp_path)
    assert result["status"] == "uncertain" and result["accepted"] is False
    assert events(tmp_path)[-1] == {"event": "report_refused", "http_status": 409}
    assert "model_started" not in [row["event"] for row in events(tmp_path)]


def test_malformed_heartbeat_stops_work_instead_of_outliving_the_lease(tmp_path):
    server = Server(EXAMPLE)
    server.heartbeat = lambda lease: {}
    assert run(server, EXAMPLE, tmp_path)["status"] == "uncertain"
    assert "model_started" not in [row["event"] for row in events(tmp_path)]


def test_transient_heartbeat_and_complete_failures_do_not_lose_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.time, "sleep", lambda _: None)
    server = Server(EXAMPLE)
    server.heartbeat_errors = [httpx.ConnectError("down"), http_error(503)]
    server.complete_errors = [httpx.ReadTimeout("lost"), http_error(503)]
    assert run(server, EXAMPLE, tmp_path, heartbeat_s=0.1)["status"] == "succeeded"
    assert len(server.reports) == 3 and server.reports[0] == server.reports[1] == server.reports[2]


def test_lease_that_cannot_be_renewed_lapses_before_the_harness_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("harness started"))
    server = Server(EXAMPLE)
    server.lease["lease_ttl_s"] = 1
    server.heartbeat_errors = [httpx.ConnectError("down")] * 100
    assert run(server, EXAMPLE, tmp_path, heartbeat_s=0.1)["status"] == "uncertain"


def test_container_without_confirmed_removal_never_reports_a_terminal(tmp_path, monkeypatch):
    server = Server(EXAMPLE)
    monkeypatch.setattr(runtime, "container_ready", lambda image: None)
    monkeypatch.setattr(runtime, "container_gone", lambda name: False)
    monkeypatch.setattr(runtime, "harness_command", lambda isolation, name, image: [sys.executable, "-I", "-c", "print('{}')"])
    with pytest.raises(RuntimeError, match="isolation"):
        run(server, EXAMPLE, tmp_path, isolation="container")
    assert server.reports == []


@pytest.mark.parametrize("listings,gone", [([b"abc", b"abc", b""], True), ([b"abc"] * 1000, False)])
def test_container_removal_in_progress_is_waited_for_within_a_limit(monkeypatch, listings, gone):
    clock = iter(range(1000))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(runtime.time, "sleep", lambda _: None)
    def docker(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=listings.pop(0) if command[1] == "ps" else b"")
    monkeypatch.setattr(runtime.subprocess, "run", docker)
    assert runtime.container_gone("evalops-fixture-attempt_1") is gone


def test_container_with_a_network_route_is_refused_before_any_call(tmp_path, monkeypatch):
    server = Server(EXAMPLE)
    monkeypatch.setattr(runtime, "container_ready", lambda image: None)
    monkeypatch.setattr(runtime, "container_gone", lambda name: True)
    monkeypatch.setattr(runtime, "harness_command", lambda isolation, name, image: [
        sys.executable, "-I", "-c", "import sys; print('{\"type\": \"ready\", \"egress\": true}', flush=True); sys.stdin.readline()"])
    assert run(server, EXAMPLE, tmp_path, isolation="container")["status"] == "failed"
    assert server.reports[0]["exit_reason"].startswith("policy:egress_not_denied")


def test_container_command_is_exactly_the_documented_isolation():
    """Compared whole: an extra mount, variable or port, or a missing user, must fail here."""
    command = runtime.harness_command("container", "evalops-fixture-attempt_1", "sha256:abc")
    # The Docker CLI copies proxy URLs, with their passwords, from its own config unless they are set here.
    proxies = [part for name in ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY") for part in ("--env", f"{name}=", "--env", f"{name.lower()}=")]
    assert command[:-1] == [
        "docker", "run", "--rm", "--interactive", "--pull", "never", "--name", "evalops-fixture-attempt_1", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534", "--memory", "256m", "--cpus", "1", "--pids-limit", "64",
        *proxies, "sha256:abc", "python", "-I", "-c"]
    assert command[-1] == Path(runtime.__file__).with_name("_fixture_harness.py").read_text(encoding="utf-8")


def test_container_runs_and_records_the_inspected_image_without_evalops_variables(tmp_path, monkeypatch):
    identity, seen = "sha256:" + "a" * 64, {}
    def docker(command, **kwargs):
        assert command[:3] == ["docker", "image", "inspect"] and command[-1] == "custom:latest"
        return subprocess.CompletedProcess(command, 0, stdout=identity + "\n")
    source = runtime.harness_command("process", "", "")[-1].replace("egress=has_route()", "egress=False")
    def command(isolation, name, image):
        seen["image"] = image
        return [sys.executable, "-I", "-c", source]
    original = runtime.subprocess.Popen
    def spy(*args, **kwargs):
        seen["env"] = kwargs["env"]
        return original(*args, **kwargs)
    monkeypatch.setenv("EVALOPS_RUNNER_KEY", "runner-secret")
    monkeypatch.setenv("EVALOPS_API_KEY", "service-secret")
    monkeypatch.setattr(runtime, "container_gone", lambda name: True)
    monkeypatch.setattr(runtime, "harness_command", command)
    monkeypatch.setattr(runtime.subprocess, "Popen", spy)
    monkeypatch.setattr(runtime.subprocess, "run", docker)
    assert run(Server(EXAMPLE), EXAMPLE, tmp_path, isolation="container", image="custom:latest")["status"] == "succeeded"
    assert events(tmp_path)[0]["image"] == seen["image"] == identity
    assert "PATH" in seen["env"] and not [name for name in seen["env"] if name.startswith("EVALOPS_")]


def test_missing_image_is_refused_before_claiming(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 1, stdout=""))
    server = Server(EXAMPLE)
    with pytest.raises(ValueError, match="local image"):
        run(server, EXAMPLE, tmp_path, isolation="container")
    assert server.claim_keys == []


def test_harness_child_receives_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("EVALOPS_RUNNER_KEY", "runner-secret")
    seen = {}
    original = runtime.subprocess.Popen
    def spy(*args, **kwargs):
        seen.update(kwargs["env"])
        return original(*args, **kwargs)
    monkeypatch.setattr(runtime.subprocess, "Popen", spy)
    assert run(Server(EXAMPLE), EXAMPLE, tmp_path)["status"] == "succeeded"
    assert "runner-secret" not in seen.values()


def test_harness_exits_when_the_supervisor_disappears():
    child = subprocess.Popen(runtime.harness_command("process", "unused", "unused"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert json.loads(child.stdout.readline())["type"] == "ready"
    child.stdin.close()
    assert child.wait(timeout=10) != 0
    child.stdout.close()


def test_cli_runs_one_lease_and_maps_outcomes(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("EVALOPS_RUNNER_KEY", "runner-key")
    outcomes = [None, {"status": "succeeded", "accepted": True}, {"status": "cancelled", "accepted": True}, {"status": "succeeded", "accepted": False}]
    seen = []
    def run_once(client, runner_id, fixture, evidence_dir, **kwargs):
        seen.append((runner_id, fixture, evidence_dir, kwargs))
        return outcomes[len(seen) - 1]
    monkeypatch.setattr(cli, "run_fixture", run_once)
    args = ["runner-fixture", "runner", "--fixture", "f.json", "--evidence-dir", str(tmp_path), "--json"]
    assert [cli.main(args) for _ in outcomes] == [0, 0, 1, 1]
    assert json.loads(capsys.readouterr().out.splitlines()[0]) == {"lease": None}
    assert seen[0] == ("runner", "f.json", str(tmp_path), {"isolation": "container", "image": "python:3.12-slim", "heartbeat_s": None})
    monkeypatch.setattr(cli, "run_fixture", lambda *a, **k: (_ for _ in ()).throw(ValueError("fixture is malformed")))
    assert cli.main(args) == 2 and "fixture is malformed" in capsys.readouterr().err
    monkeypatch.delenv("EVALOPS_RUNNER_KEY")
    monkeypatch.setenv("EVALOPS_API_KEY", "ordinary-key")
    assert cli.main(args) == 2 and "EVALOPS_RUNNER_KEY" in capsys.readouterr().err
