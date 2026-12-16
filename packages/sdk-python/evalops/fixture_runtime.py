"""Runs one leased execution with a fake model and fake tools; no real provider is ever called.

The supervisor holds the runner key, serves the sealed fixture and enforces the manifest limits. The harness child
has no credentials and, with container isolation, no network. Death of the supervisor never repeats a call: the first
heartbeat makes the API stop re-issuing the claim, and the lapsed lease becomes uncertain with the budget still held.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

ADAPTER = {"id": "evalops-fixture", "version": "1"}
PRICING_VERSION = "evalops-fixture@1"
IMAGE = "python:3.12-slim"
SAFE_EFFECTS = {"read", "simulated_write"}
MAX_LINE = 1_000_000
MAX_DELAY_MS = 86_400_000  # the longest wall_time_s that a manifest accepts
MAX_FIXTURE = 250_000  # JSON escapes can triple it; a result reused by many steps can still pass MAX_LINE, which fails closed
CLAIM_RETRY_S = 30
HEARTBEAT_JOIN_S = 10
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY")
REMOVAL_TIMEOUT_S = 20


class _Stop(Exception):
    """The run ended; args are (status, reason)."""


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value) -> str:
    return "sha256:" + hashlib.sha256(canonical(value).encode()).hexdigest()


def _natural(value) -> bool:
    return type(value) is int and value >= 0


def _delay(value) -> bool:
    return _natural(value) and value <= MAX_DELAY_MS


def _texts(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _usd(value) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("fixture cost_usd must be a decimal string or null")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError("fixture cost_usd is not a decimal") from None
    if not amount.is_finite() or not 0 <= amount <= 1_000_000_000 or amount != round(amount, 8):
        raise ValueError("fixture cost_usd must be between 0 and 1000000000 with at most 8 places")
    return amount


def load_fixture(path) -> dict:
    """Refuse a malformed file before claiming. A valid script may still run out of replies, which fails closed later."""
    raw = Path(path).read_bytes()
    if len(raw) > MAX_FIXTURE:
        raise ValueError(f"fixture is larger than {MAX_FIXTURE} bytes")
    try:
        data = json.loads(raw)
        turns, steps, tools = data["turns"], [], {}
        digest(data)  # text that cannot be hashed later, such as a lone surrogate, must fail here
        if data["schema_version"] != 1 or not _texts(turns) or not turns:
            raise ValueError("fixture needs schema_version 1 and text turns")
        for step in data["model"]:
            if ("tool" in step) == ("text" in step) or not _natural(step["tokens"]) or not _delay(step.get("delay_ms", 0)):
                raise ValueError("fixture model step is invalid")
            if not isinstance(step["text"] if "text" in step else step["tool"]["name"], str):
                raise ValueError("fixture model step needs a text reply or a tool name")
            reply = {"text": step["text"]} if "text" in step else {
                "tool": {"name": step["tool"]["name"], "arguments": dict(step["tool"]["arguments"])}}
            steps.append({"reply": reply, "tokens": step["tokens"], "delay_ms": step.get("delay_ms", 0),
                          "cost": None if step["cost_usd"] is None else _usd(step["cost_usd"])})
        for tool in data["tools"]:
            key = (tool["name"], canonical(tool["arguments"]))
            if tool["effect"] not in SAFE_EFFECTS or key in tools or not isinstance(tool["name"], str) or not _delay(tool.get("delay_ms", 0)):
                raise ValueError("fixture tool must be unique, named, at most one day long and declare a read or simulated_write effect")
            tools[key] = {"result": tool["result"], "delay_ms": tool.get("delay_ms", 0)}
        return {"digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "initial_state": data["initial_state"],
                "turns": turns, "model": steps, "tools": tools}
    except (KeyError, TypeError, AttributeError, UnicodeError, RecursionError) as error:
        raise ValueError(f"fixture is malformed: {type(error).__name__}: {error}") from None


def harness_command(isolation: str, name: str, image: str) -> list:
    # The source travels as an argument, so the container needs no host mount.
    source = Path(__file__).with_name("_fixture_harness.py").read_text(encoding="utf-8")
    if isolation == "process":
        return [sys.executable, "-I", "-c", source]
    # Without these, the Docker CLI copies proxy URLs, which may carry a password, from its own config.
    proxies = [part for name in PROXY_VARIABLES for value in (name, name.lower()) for part in ("--env", f"{value}=")]
    return ["docker", "run", "--rm", "--interactive", "--pull", "never", "--name", name, "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534", "--memory", "256m",
            "--cpus", "1", "--pids-limit", "64", *proxies, image, "python", "-I", "-c", source]


def container_ready(image: str) -> str:
    """Return the image ID: a tag can move, so the ID is what runs and what the evidence records."""
    try:
        found = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", timeout=30)
        identity = found.stdout.strip() if found.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        identity = ""
    if not identity:
        raise ValueError(f"container isolation needs a running Docker with the local image {image}")
    return identity


def container_gone(name: str) -> bool:
    """Force removal and wait for it: docker rm returns early while the --rm cleanup is still in progress."""
    deadline = time.monotonic() + REMOVAL_TIMEOUT_S
    try:
        subprocess.run(["docker", "rm", "--force", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=REMOVAL_TIMEOUT_S)
        while True:
            listed = subprocess.run(["docker", "ps", "--all", "--quiet", "--filter", f"name=^/{name}$"], capture_output=True, timeout=REMOVAL_TIMEOUT_S)
            if listed.returncode == 0 and not listed.stdout.strip():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
    except (OSError, subprocess.TimeoutExpired):
        return False


def _now() -> float:
    """time.monotonic() stops while the host sleeps on macOS and Linux, but the lease keeps running on the server."""
    if not hasattr(time, "clock_gettime"):
        return time.monotonic()
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def _transient(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in (408, 429) or error.response.status_code >= 500
    return isinstance(error, httpx.TransportError)


def _retry(call, deadline):
    """Claim and complete are idempotent, so a lost response is repeated with the same key or body."""
    delay = 1
    while True:
        try:
            return call()
        except httpx.HTTPError as error:
            if not _transient(error) or _now() + delay >= deadline:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 5)


def run_once(client, runner_id: str, fixture, evidence_dir, *, isolation: str = "container", image: str = IMAGE,
             heartbeat_s: float | None = None) -> dict | None:
    """Claim, execute and report at most one execution. Returns None when the queue is empty."""
    if isolation not in ("container", "process") or (heartbeat_s is not None and not heartbeat_s > 0):
        raise ValueError("invalid isolation or heartbeat interval")
    loaded = load_fixture(fixture)
    evidence = Path(evidence_dir)
    evidence.mkdir(parents=True, exist_ok=True)
    tempfile.TemporaryFile(dir=evidence).close()  # an unwritable folder must not consume an admitted execution
    image = container_ready(image) if isolation == "container" else None
    claim_key, sent = str(uuid.uuid4()), []

    def claim():
        sent.append(_now())
        try:
            return client.claim(runner_id, idempotency_key=claim_key)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            sent.pop()  # never reached the API, so it cannot have been granted
            raise

    lease = _retry(claim, _now() + CLAIM_RETRY_S)
    if lease is None:
        return None
    run = _Run(client, lease, loaded, evidence, isolation, image, heartbeat_s, sent[0], claim)
    try:
        return run.execute()
    finally:
        if run.interrupted:
            raise KeyboardInterrupt  # even when publishing failed, so a caller that tolerates HTTP errors still stops


class _Run:
    def __init__(self, client, lease, fixture, evidence, isolation, image, heartbeat_s, granted, claim):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", lease["attempt_id"]):
            raise ValueError("unexpected attempt id")
        self.client, self.lease, self.fixture, self.isolation, self.image = client, lease, fixture, isolation, image
        self.claim = claim
        self.limits = lease["manifest"]["limits"]
        self.interval = min(heartbeat_s or lease["heartbeat_interval_s"], lease["heartbeat_interval_s"])
        # The answer may come from a retry, so both limits count from the first claim that may have been granted.
        self.confirmed, self.deadline = granted, granted + self.limits["wall_time_s"]
        # Exclusive creation: an attempt that already left evidence here is never executed again.
        self.journal = open(evidence / f"{lease['attempt_id']}.jsonl", "x", encoding="utf-8")
        self.sealed = hashlib.sha256()
        self.container = f"evalops-fixture-{lease['attempt_id']}"
        self.child, self.interrupted, self.orphaned = None, False, False
        self.halt, self.delivered, self.stopped = threading.Event(), threading.Event(), None
        self.cost, self.tokens, self.model_calls, self.tool_calls = Decimal(0), 0, 0, 0
        self.unconfirmed_charges = 0

    def execute(self) -> dict:
        with self.journal:
            status, reason = self._supervise()
            evidence_digest = "sha256:" + self.sealed.hexdigest()
            known = self.unconfirmed_charges == 0
            report = {"status": status, "exit_reason": f"{reason} isolation={self.isolation} evidence={evidence_digest}"[:2000],
                      "capture_status": {"succeeded": "complete", "uncertain": "uncertain"}.get(status, "partial"),
                      "cost": {"state": "provided", "amount_usd": format(self.cost.quantize(Decimal("0.00000001")), "f"),
                               "measurement_source": "fixture_declared", "pricing_version": PRICING_VERSION} if known else {"state": "unknown"}}
            try:
                self._write({"event": "outcome", **report})
            except OSError:
                pass  # the API must still learn the outcome; a disk that keeps failing raises on the next write
            accepted = True
            try:
                _retry(lambda: self.client.complete(self.lease, report), self.confirmed + self.lease["lease_ttl_s"])
                self._write({"event": "report_accepted"})
            except httpx.HTTPStatusError as error:
                accepted = False  # the API keeps a refused report as late evidence without changing the terminal state
                self._write({"event": "report_refused", "http_status": error.response.status_code})
        return {"execution_id": self.lease["execution_id"], "attempt_id": self.lease["attempt_id"], "accepted": accepted,
                "evidence_digest": evidence_digest, **report}

    def _supervise(self):
        threads = [threading.Thread(target=target, daemon=True) for target in (self._watch, self._beat)]
        try:
            outcome = self._work(threads)
        except _Stop as stop:
            outcome = self.stopped or stop.args
        except KeyboardInterrupt:
            self.interrupted = True
            outcome = self.stopped or ("failed", "operator:interrupted")
        except Exception as error:  # silence would keep the hold and the slot although the work has ended
            outcome = self.stopped or ("failed", f"infra:supervisor_error error={type(error).__name__}")
        finally:
            self.halt.set()
            isolated = self._end_child()
            for thread in threads:
                if thread.ident:
                    thread.join(HEARTBEAT_JOIN_S)  # an answer that trickles in never times out; the report must still go
        if not isolated:
            # A terminal report is the isolation ack that frees the slot, so stay silent and let the lease lapse.
            raise RuntimeError("harness isolation could not be confirmed as ended; no report was sent")
        return outcome

    def _work(self, threads):
        manifest, sealed = self.lease["manifest"], self.fixture["digest"]
        self._record("started", manifest_hash=self.lease["manifest_hash"], fixture=sealed, isolation=self.isolation, image=self.image)
        if (manifest["mode"] != "agent_behavioral" or manifest["repetitions"] != 1
                or any(manifest["adapter"][key] != value for key, value in ADAPTER.items())):
            return "failed", "policy:manifest_not_supported"
        if list(manifest["fixture_digests"]) != [sealed] or manifest["initial_state_digest"] != sealed:
            return "failed", "data:fixture_digest_mismatch"
        for thread in threads:
            thread.start()
        # shortcut: a fixture needs no scratch files; give the container a tmpfs when a harness writes to disk.
        with tempfile.TemporaryDirectory() as workdir:
            return self._converse(workdir)

    def _limit(self):
        """Whichever clock runs out first, and the outcome it means."""
        return min((self.deadline, ("timed_out", "policy:wall_time_s")),
                   (self.confirmed + self.lease["lease_ttl_s"], ("uncertain", "infra:lease_lapsed")))

    def _watch(self):
        """Never talks to the API, so an unanswered heartbeat cannot let work outlive its limits."""
        ends, outcome = self._limit()
        while not self.halt.wait(max(ends - _now(), 0)):
            ends, outcome = self._limit()
            if _now() >= ends:
                return self._stop(*outcome)

    def _beat(self):
        wait = 0.0
        while not self.halt.wait(wait):
            wait, sent = self.interval, _now()
            try:
                cancelled = self.client.heartbeat(self.lease)["cancel_requested"]
            except Exception as error:  # a silently dead heartbeat would let work outlive its lease
                if _transient(error):
                    continue
                if not self._reissued():
                    return self._stop("uncertain", "infra:lease_refused")
                wait = 0.0
            else:
                self.confirmed = sent
                if cancelled:
                    return self._stop("cancelled", "operator:cancel_requested")
                self.delivered.set()

    def _reissued(self) -> bool:
        """Until the first heartbeat the API answers the same claim with a new token, so a delayed duplicate may have replaced ours."""
        claim, self.claim = self.claim, None
        if claim is None or self.delivered.is_set():
            return False
        try:
            lease = claim()
        except Exception:
            return False
        if lease is None or lease["attempt_id"] != self.lease["attempt_id"]:
            return False
        self.lease = lease
        return True

    def _stop(self, status, reason):
        self.stopped = (status, reason)
        self.halt.set()
        self.delivered.set()
        if self.child is not None:
            self.child.kill()  # unblocks the supervisor; _end_child confirms the container is gone

    def _end_child(self) -> bool:
        if self.child is None:
            return not self.orphaned
        self.child.kill()
        self.child.wait()
        try:
            self.child.stdin.close()
        except OSError:
            pass  # flushes a reply that the dead harness never read
        self.child.stdout.close()
        return self.isolation == "process" or container_gone(self.container)

    def _converse(self, workdir):
        self.delivered.wait()
        self._check()
        environment = {} if self.isolation == "process" else {key: value for key, value in os.environ.items() if not key.startswith("EVALOPS_")}
        try:
            self.child = subprocess.Popen(harness_command(self.isolation, self.container, self.image), cwd=workdir, env=environment,
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
        except KeyboardInterrupt:
            self.orphaned = True  # the process may exist although nobody holds it
            raise
        self._check()
        ready = self._read("ready")
        if self.isolation == "container" and ready.get("egress") is not False:
            raise _Stop("failed", "policy:egress_not_denied")
        self._record("harness_ready", egress_route=ready.get("egress"))
        self._send({"initial_state": self.fixture["initial_state"], "turns": self.fixture["turns"]})
        while True:
            request = self._read("model", "tool", "done")
            if request["type"] == "done":
                outputs = request.get("outputs")
                if not _texts(outputs) or len(outputs) != len(self.fixture["turns"]):
                    raise _Stop("failed", "infra:harness_protocol")
                self._record("done", outputs=digest(outputs))
                return "succeeded", f"fixture_completed turns={len(self.fixture['turns'])} model_calls={self.model_calls} tool_calls={self.tool_calls}"
            self._send(self._model(request) if request["type"] == "model" else self._tool(request))

    def _model(self, request):
        if self.model_calls == len(self.fixture["model"]):
            raise _Stop("failed", "data:fixture_model_exhausted")
        step = self.fixture["model"][self.model_calls]
        if self.unconfirmed_charges:
            raise _Stop("uncertain", "policy:unreported_charge")
        if self.tokens + step["tokens"] > self.limits["max_tokens"]:
            raise _Stop("failed", "policy:max_tokens")
        if self.cost + (step["cost"] or 0) > Decimal(self.limits["max_cost_usd"]):
            raise _Stop("failed", "policy:max_cost_usd")
        self.model_calls += 1
        self.unconfirmed_charges += 1  # from here the provider may charge even if the answer never arrives
        self._record("model_started", request=digest(request.get("messages")))
        self._pause(step["delay_ms"])
        self.tokens += step["tokens"]
        if step["cost"] is not None:
            self.cost += step["cost"]
            self.unconfirmed_charges -= 1
        self._record("model_finished", response=digest(step["reply"]), tokens=step["tokens"], cost_usd=None if step["cost"] is None else format(step["cost"], "f"))
        return step["reply"]

    def _tool(self, request):
        name, arguments = str(request.get("name")), canonical(request.get("arguments"))
        tool = self.fixture["tools"].get((name, arguments))
        if tool is None:
            raise _Stop("failed", "data:fixture_missing")  # never fall back to a real tool
        if self.tool_calls >= self.limits["max_tool_calls"]:
            raise _Stop("failed", "policy:max_tool_calls")
        self.tool_calls += 1
        self._record("tool_started", name=name, request=digest(request.get("arguments")))
        self._pause(tool["delay_ms"])
        self._record("tool_finished", name=name, response=digest(tool["result"]))
        return tool["result"]

    def _check(self):
        ends, outcome = self._limit()  # read here too, because the watcher may wake late
        if self.halt.is_set() or _now() >= ends:
            raise _Stop(*(self.stopped or outcome))

    def _pause(self, delay_ms):
        self.halt.wait(delay_ms / 1000)
        self._check()

    def _read(self, *expected):
        try:
            line = self.child.stdout.readline(MAX_LINE)
            self._check()
            if not line:
                raise _Stop("failed", "infra:harness_exited")
            request = json.loads(line)
            digest(request)  # text that cannot be hashed is refused before it can start a call
        except (ValueError, RecursionError):
            request = None
        if not isinstance(request, dict) or request.get("type") not in expected:
            raise _Stop("failed", "infra:harness_protocol")
        return request

    def _send(self, value):
        try:
            self.child.stdin.write(json.dumps(value) + "\n")
            self.child.stdin.flush()
        except OSError:
            self._check()
            raise _Stop("failed", "infra:harness_exited") from None

    def _record(self, event, **fields):
        """Hashes and identifiers only. Two runs of the same manifest and fixture produce the same sealed digest."""
        self.sealed.update(self._write({"event": event, **fields}).encode())

    def _write(self, value) -> str:
        line = canonical(value) + "\n"
        self.journal.write(line)
        self.journal.flush()
        os.fsync(self.journal.fileno())
        return line
