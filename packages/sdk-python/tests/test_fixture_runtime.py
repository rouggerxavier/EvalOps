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
])
def test_invalid_fixture_is_refused_before_claiming(tmp_path, change):
    path = write(tmp_path, change)
    server = Server(path)
    with pytest.raises(ValueError):
        run(server, path, tmp_path)
    assert server.claim_keys == []


def test_cancel_during_a_tool_kills_the_harness_before_the_ack(tmp_path):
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
        threading.Timer(0.5, server.cancel.set).start()
        result = run(server, path, tmp_path, heartbeat_s=0.1)
    finally:
        runtime.subprocess.Popen = original
    assert time.monotonic() - started < 15
    assert result["status"] == "cancelled" and len(server.reports) == 1
    assert server.reports[0]["cost"]["amount_usd"] == "0.00150000"
    assert [row["event"] for row in events(tmp_path)].count("model_started") == 1
    assert "tool_finished" not in [row["event"] for row in events(tmp_path)]


def test_cancel_during_a_model_call_reports_unknown_cost_instead_of_zero(tmp_path):
    path = write(tmp_path, lambda f: f["model"][0].update(delay_ms=60_000))
    server = Server(path)
    threading.Timer(0.5, server.cancel.set).start()
    assert run(server, path, tmp_path, heartbeat_s=0.1)["status"] == "cancelled"
    assert server.reports[0]["cost"] == {"state": "unknown"}


def test_harness_killed_during_a_tool_still_reports_the_known_cost(tmp_path, monkeypatch):
    path = write(tmp_path, lambda f: f["tools"][0].update(delay_ms=400))
    original, children = runtime.subprocess.Popen, []
    def spawn(*args, **kwargs):
        children.append(original(*args, **kwargs))
        return children[0]
    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    record = runtime._Run._record
    def killing(self, event, **fields):
        record(self, event, **fields)
        if event == "tool_started":
            children[0].kill()  # the reply is written to a pipe nobody reads
            children[0].wait()
    monkeypatch.setattr(runtime._Run, "_record", killing)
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
    server = Server(path, wall_time_s=1)
    assert run(server, path, tmp_path)["status"] == "timed_out"
    assert server.reports[0]["cost"]["amount_usd"] == "0.00150000"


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


def test_container_command_denies_network_credentials_and_host_files():
    command = runtime.harness_command("container", "evalops-fixture-attempt_1", "python:3.12-slim")
    joined = " ".join(command[:-1])
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--memory 256m", "--cpus 1", "--pids-limit 64", "--pull never"):
        assert flag in joined
    assert "-v" not in command and "-e" not in command and "--volume" not in joined
    passed = [command[index + 1] for index, part in enumerate(command) if part == "--env"]
    # The Docker CLI copies proxy URLs, with their passwords, from its own config unless they are set here.
    assert {"HTTP_PROXY=", "https_proxy=", "ALL_PROXY="} <= set(passed) and all(value.endswith("=") for value in passed)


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
