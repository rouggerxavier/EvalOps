"""Opt-in proofs of the fixture runner: real HTTP API, PostgreSQL, Redis, SDK process and network-less container.

Needs Docker with the local image python:3.12-slim, the PostgreSQL target of test_runner_leases_postgres and
EVALOPS_FIXTURE_TEST_REDIS_URL, only 127.0.0.1:18686 (local) or 127.0.0.1:18684 (CI migrate-postgres job).
No provider is called: model replies, tools and costs come from examples/fixture-runner.
"""
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from redis import Redis
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from test_runner_leases_postgres import target

ROOT = Path(__file__).resolve().parents[4]
SDK = ROOT / "packages" / "sdk-python"
EXAMPLE = ROOT / "examples" / "fixture-runner" / "two-turn.json"
ADAPTER = {"id": "evalops-fixture", "version": "1"}
SLOW_TOOL_MS = 120_000


def wait_for(check, timeout=30, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    pytest.fail(f"timed out waiting for {message}")


def containers():
    return subprocess.run(["docker", "ps", "--all", "--quiet", "--filter", "name=evalops-fixture-attempt"], check=True, capture_output=True, text=True).stdout.split()


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    redis_url = os.environ.get("EVALOPS_FIXTURE_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("dedicated Redis target not configured")
    parsed = make_url(redis_url)
    assert parsed.host == "127.0.0.1" and parsed.port in {18686, 18684}
    url, schema = target(), "fixture_runtime_" + uuid4().hex
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "DATABASE_URL": url, "PGOPTIONS": f"-csearch_path={schema}", "EVALOPS_USE_ALEMBIC": "1", "REDIS_URL": redis_url,
           "EVALOPS_RATE_LIMIT_BACKEND": "redis", "APP_ENV": "test", "JWT_SECRET": uuid4().hex + uuid4().hex}
    log = tmp_path_factory.mktemp("api") / "api.log"
    with log.open("w") as output:
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], cwd=ROOT / "apps" / "api", env=env, stdout=output, stderr=output)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    base = f"http://127.0.0.1:{port}/v1"
    def ready():
        assert server.poll() is None, log.read_text()[-3000:]
        try:
            return httpx.get(f"http://127.0.0.1:{port}/health/readiness").status_code == 200
        except httpx.TransportError:
            return False
    try:
        wait_for(ready, 60, "API readiness")
        yield {"url": base, "engine": engine, "redis": Redis.from_url(redis_url)}
    finally:
        server.terminate()
        server.wait(timeout=20)
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


class Scenario:
    def __init__(self, api, tmp_path, *, slow_tool=False):
        self.api, self.evidence, self.fixture = api, tmp_path / "evidence", tmp_path / "fixture.json"
        content = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        if slow_tool:
            content["tools"][0]["delay_ms"] = SLOW_TOOL_MS
        self.fixture.write_text(json.dumps(content), encoding="utf-8")
        sealed = "sha256:" + hashlib.sha256(self.fixture.read_bytes()).hexdigest()
        stamp = uuid4().hex
        registered = self.post("/auth/register", {"email": f"{stamp}@example.test", "name": "Owner", "password": "Fixture-test-123!", "org_name": stamp, "project_name": "Fixture"}, headers={})
        self.headers = {"Authorization": f"Bearer {registered['token']}"}
        self.project = registered["workspace"]["project_id"]
        assert self.capabilities()["dispatch"] is False
        money = {"max_cost_per_run_usd": "0.01", "monthly_budget_usd": "0.01", "max_parallel": 1}
        self.put("execution-policy", {"enabled": True, "allowed_adapters": [ADAPTER], **money})
        self.put("organization-execution-budget", {"enabled": True, "monthly_budget_usd": "0.01", "max_parallel": 1})
        dataset = self.post(f"/projects/{self.project}/datasets", {"slug": stamp, "task_type": "regression", "task_schema": {"target": {"name": "value", "unit": "1"}},
            "access": {"environment": "dev"}, "items": [{"sample_id": "s1", "input": {}, "expected_output": {"value": 1}}]})
        snapshot = self.post(f"/datasets/{dataset['id']}/snapshots", {"environment": "dev"})
        model = self.post(f"/projects/{self.project}/model-versions", {"model": {"name": "fixture", "version_ref": "1"}, "access": {"environment": "dev"}})
        self.runner = self.post(f"/projects/{self.project}/runners", {"name": "Fixture", "environments": ["dev"], "adapter_versions": [ADAPTER]})["id"]
        self.key = self.post(f"/runners/{self.runner}/credentials", {"expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()})["key"]
        zero = "sha256:" + "0" * 64
        manifest = {"mode": "agent_behavioral", "environment": "dev", "snapshot_id": snapshot["id"], "snapshot_hash": snapshot["content_hash"],
            "candidate": {"application_ref": "fixture@1", "code_commit": "fixture", "code_dirty": False, "config_digest": zero, "model_versions": [model["id"]]},
            "adapter": {**ADAPTER, "environment_digest": zero, "runtime": "python:3.12-slim"}, "initial_state_digest": sealed, "fixture_digests": [sealed],
            "limits": {"max_cost_usd": "0.01", "wall_time_s": 120, "max_tool_calls": 2, "max_tokens": 1000, "max_parallel": 1}}
        self.plan = self.post(f"/projects/{self.project}/execution-plans", {"runner_id": self.runner, "manifest": manifest})["id"]
        # Admission by a service key: its rate limit lives in Redis and its validity is not tied to a 15-minute login.
        principal = self.post(f"/projects/{self.project}/service-principals", {"name": "Automation"})["id"]
        self.admission = {"X-EvalOps-Key": self.post(f"/projects/{self.project}/api-keys", {"name": "Automation", "environment": "dev", "service_principal_id": principal,
            "scopes": ["read", "write", "evaluate"], "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})["key"]}
        self.execution = self.post(f"/projects/{self.project}/executions", {"plan_id": self.plan}, headers=self.admission)["id"]

    def post(self, path, body, headers=None, status=None):
        response = httpx.post(self.api["url"] + path, json=body, headers={**(self.headers if headers is None else headers), "Idempotency-Key": str(uuid4())}, timeout=20)
        assert response.status_code == status if status else response.is_success, response.text
        return response.json()

    def put(self, resource, body):
        response = httpx.put(f"{self.api['url']}/projects/{self.project}/{resource}", json=body, headers={**self.headers, "If-Match": "0", "Idempotency-Key": str(uuid4())}, timeout=20)
        assert response.is_success, response.text

    def get(self, path):
        response = httpx.get(self.api["url"] + path, headers=self.headers, timeout=20)
        assert response.is_success, response.text
        return response.json()

    def capabilities(self):
        return self.get(f"/projects/{self.project}/capabilities")["execution_capabilities"]

    def worker(self):
        env = {**os.environ, "PYTHONPATH": str(SDK), "EVALOPS_RUNNER_KEY": self.key, "EVALOPS_API_URL": self.api["url"]}
        return subprocess.Popen([sys.executable, "-m", "evalops.cli", "runner-fixture", self.runner, "--fixture", str(self.fixture), "--evidence-dir", str(self.evidence),
                                 "--heartbeat-s", "0.3", "--json"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)

    def finish(self, worker):
        output, errors = worker.communicate(timeout=60)
        assert output, errors
        return worker.returncode, json.loads(output)

    def events(self):
        return [json.loads(line) for path in self.evidence.glob("*.jsonl") for line in path.read_text(encoding="utf-8").splitlines() if line.endswith("}")]

    def count(self, event):
        return sum(row["event"] == event for row in self.events())

    def ledger(self):
        balance = self.get(f"/executions/{self.execution}/budget")
        return balance, [row["kind"] for row in balance["entries"]]


def test_two_turns_in_a_networkless_container_settle_the_exact_cost(api, tmp_path):
    ctx = Scenario(api, tmp_path)
    assert ctx.capabilities()["dispatch"] is True and ctx.capabilities()["managed_sandbox"] is False
    assert api["redis"].keys("evalops:rl:*"), "the API did not use the dedicated Redis"
    code, result = ctx.finish(ctx.worker())
    assert (code, result["status"], result["accepted"]) == (0, "succeeded", True)
    assert next(row for row in ctx.events() if row["event"] == "harness_ready")["egress_route"] is False
    assert next(row for row in ctx.events() if row["event"] == "started")["image"].startswith("sha256:")
    execution = ctx.get(f"/executions/{ctx.execution}")
    assert execution["status"] == "succeeded" and len(execution["attempts"]) == 1
    assert result["evidence_digest"] in execution["attempts"][0]["result"]["exit_reason"]
    balance, kinds = ctx.ledger()
    assert (balance["known_spent_usd"], balance["held_usd"], balance["slots_active"]) == ("0.00537500", "0.00000000", False)
    assert sorted(kinds) == ["release", "reserve", "settle"]
    assert containers() == []


def test_delayed_duplicate_claim_does_not_lose_the_execution(api, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SDK))
    from evalops.fixture_runtime import run_once
    from evalops.runner import RunnerClient
    class Delayed(RunnerClient):
        calls = 0
        def claim(self, runner_id, *, idempotency_key):
            lease = super().claim(runner_id, idempotency_key=idempotency_key)
            self.calls += 1
            if self.calls == 1:  # a copy held back by the network reaches the API last and replaces the token in use
                super().claim(runner_id, idempotency_key=idempotency_key)
            return lease
    ctx = Scenario(api, tmp_path)
    client = Delayed(runner_key=ctx.key, api_url=api["url"])
    result = run_once(client, ctx.runner, ctx.fixture, ctx.evidence)
    assert (result["status"], result["accepted"], client.calls) == ("succeeded", True, 2)
    balance, kinds = ctx.ledger()
    assert (balance["known_spent_usd"], balance["held_usd"], balance["slots_active"]) == ("0.00537500", "0.00000000", False)
    assert sorted(kinds) == ["release", "reserve", "settle"] and ctx.count("model_started") == 4


def test_worker_killed_after_spend_never_repeats_the_call(api, tmp_path):
    ctx = Scenario(api, tmp_path, slow_tool=True)
    worker = ctx.worker()
    wait_for(lambda: ctx.count("tool_started"), message="spend followed by a running tool")
    assert ctx.count("model_finished") == 1 and len(containers()) == 1
    worker.send_signal(signal.SIGKILL)
    worker.communicate(timeout=10)
    wait_for(lambda: containers() == [], message="orphan harness exit")
    # Restart inside the lease: the claim was delivered, so nothing is re-issued.
    assert ctx.finish(ctx.worker()) == (0, {"lease": None})
    assert ctx.get(f"/executions/{ctx.execution}")["status"] == "running"
    with api["engine"].begin() as conn:  # lapse the 60 s lease without waiting for it
        conn.execute(text("UPDATE execution_leases SET expires_at = now() - interval '1 second' WHERE execution_id = :id"), {"id": ctx.execution})
    assert ctx.finish(ctx.worker()) == (0, {"lease": None})
    execution = ctx.get(f"/executions/{ctx.execution}")
    assert execution["status"] == "uncertain" and execution["control"]["lease"]["state"] == "expired"
    assert execution["attempts"][0]["result"]["cost"]["state"] == "unknown"
    balance, kinds = ctx.ledger()
    assert (balance["known_spent_usd"], balance["held_usd"], balance["slots_active"], kinds) == (None, "0.01000000", True, ["reserve"])
    assert ctx.count("model_started") == 1
    ctx.post(f"/projects/{ctx.project}/executions", {"plan_id": ctx.plan}, headers=ctx.admission, status=402)  # no budget is freed for a blind retry


def test_cancel_during_a_tool_is_acknowledged_after_the_container_ends(api, tmp_path):
    ctx = Scenario(api, tmp_path, slow_tool=True)
    worker = ctx.worker()
    wait_for(lambda: ctx.count("tool_started"), message="running tool")
    assert ctx.post(f"/executions/{ctx.execution}/cancel", {})["status"] == "running"
    code, result = ctx.finish(worker)
    assert (code, result["status"], result["accepted"]) == (1, "cancelled", True)
    assert containers() == [] and ctx.count("tool_finished") == 0 and ctx.count("model_started") == 1
    assert ctx.get(f"/executions/{ctx.execution}")["status"] == "cancelled"
    balance, kinds = ctx.ledger()
    assert (balance["known_spent_usd"], balance["held_usd"], balance["slots_active"]) == ("0.00150000", "0.00000000", False)
    assert sorted(kinds) == ["release", "reserve", "settle"]


def test_ctrl_c_ends_the_container_and_settles_the_known_cost(api, tmp_path):
    ctx = Scenario(api, tmp_path, slow_tool=True)
    worker = ctx.worker()
    wait_for(lambda: ctx.count("tool_started"), message="running tool")
    os.killpg(worker.pid, signal.SIGINT)  # a terminal interrupts the runner and the Docker CLI together
    _, errors = worker.communicate(timeout=60)
    execution = ctx.get(f"/executions/{ctx.execution}")
    assert (worker.returncode != 0, execution["status"]) == (True, "failed"), errors
    assert execution["attempts"][0]["result"]["exit_reason"].startswith("operator:interrupted")
    balance, _ = ctx.ledger()
    assert (balance["known_spent_usd"], balance["held_usd"], balance["slots_active"]) == ("0.00150000", "0.00000000", False)
    assert containers() == [] and ctx.count("model_started") == 1


def test_harness_container_cannot_reach_a_listener_that_the_default_network_reaches(api):
    sys.path.insert(0, str(SDK))
    try:
        from evalops.fixture_runtime import IMAGE, harness_command
    finally:
        sys.path.remove(str(SDK))
    listener = "evalops-fixture-listener-" + uuid4().hex
    subprocess.run(["docker", "run", "--detach", "--rm", "--pull", "never", "--memory", "64m", "--name", listener, IMAGE, "python", "-m", "http.server", "8000"], check=True, capture_output=True)
    try:
        address = subprocess.run(["docker", "inspect", "--format", "{{.NetworkSettings.Networks.bridge.IPAddress}}", listener], check=True, capture_output=True, text=True).stdout.strip()
        probe = ("import socket\ndef reach(host, port):\n try:\n  socket.create_connection((host, port), 3).close(); return 'open'\n except OSError: return 'blocked'\n"
                 f"print(reach('{address}', 8000), reach('1.1.1.1', 443), reach('example.com', 443))")
        command = harness_command("container", "evalops-fixture-egress-" + uuid4().hex, IMAGE)[:-1]
        assert command[command.index("--network") + 1] == "none"
        denied = subprocess.run([*command, probe], capture_output=True, text=True, timeout=60)
        assert denied.stdout.split() == ["blocked"] * 3, denied.stderr
        control = [part for part in command if part not in {"--network", "none"}]
        local_probe = probe.replace(", reach('1.1.1.1', 443), reach('example.com', 443)", "")  # the control sends no external traffic
        def reachable():
            return subprocess.run([*control, local_probe], capture_output=True, text=True, timeout=60).stdout.split() == ["open"]
        wait_for(reachable, message="positive control through the default network")
    finally:
        subprocess.run(["docker", "rm", "--force", listener], capture_output=True)
