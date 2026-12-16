"""Offline evaluation CLI. Credentials come only from environment variables."""
import argparse
import json
import os
import sys
import uuid

import httpx
from evalops.client import Client
from evalops.fixture_runtime import IMAGE, run_once as run_fixture
from evalops.runner import RunnerClient


def main(argv=None):
    parser = argparse.ArgumentParser(prog="evalops")
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover")
    discover.add_argument("--project", required=True)
    evaluate = commands.add_parser("evaluate")
    evaluate.add_argument("--project", required=True)
    evaluate.add_argument("--prediction-set", required=True)
    evaluate.add_argument("--evaluator", choices=["regression.standard@1", "classification.standard@1"], default="regression.standard@1")
    evaluate.add_argument("--idempotency-key", default=None)
    evaluate.add_argument("--fail-on-decision", action="store_true")
    result = commands.add_parser("result")
    result.add_argument("id")
    result.add_argument("--fail-on-decision", action="store_true")
    investigation = commands.add_parser("investigation")
    investigation.add_argument("id")
    investigation.add_argument("--history", action="store_true")
    inv_create = commands.add_parser("investigation-create")
    inv_create.add_argument("--project", required=True)
    inv_create.add_argument("--environment", choices=["dev", "staging", "prod"], required=True)
    inv_create.add_argument("--file", required=True)
    inv_create.add_argument("--idempotency-key", required=True)
    inv_update = commands.add_parser("investigation-update")
    inv_update.add_argument("id")
    inv_update.add_argument("--revision", type=int, required=True)
    inv_update.add_argument("--file", required=True)
    inv_update.add_argument("--idempotency-key", required=True)
    traces = commands.add_parser("traces")
    traces.add_argument("--project", required=True)
    traces.add_argument("--environment", required=True, choices=["dev", "staging", "prod"])
    traces.add_argument("--conversation")
    traces.add_argument("--cursor")
    traces.add_argument("--limit", type=int, default=50, choices=range(1, 101), metavar="1-100")
    trace = commands.add_parser("trace")
    trace.add_argument("id")
    execution = commands.add_parser("execution")
    execution.add_argument("id")
    execution_import = commands.add_parser("execution-import")
    execution_import.add_argument("--project", required=True)
    execution_import.add_argument("--file", required=True)
    execution_import.add_argument("--idempotency-key", required=True)
    runner_capabilities = commands.add_parser("runner-capabilities")
    runner_capabilities.add_argument("id")
    runner_fixture = commands.add_parser("runner-fixture", help="run one leased execution with a fake model and fake tools")
    runner_fixture.add_argument("id")
    runner_fixture.add_argument("--fixture", required=True)
    runner_fixture.add_argument("--evidence-dir", required=True)
    runner_fixture.add_argument("--isolation", choices=["container", "process"], default="container", help="process does not deny network access")
    runner_fixture.add_argument("--image", default=IMAGE)
    runner_fixture.add_argument("--heartbeat-s", type=float, default=None, help="renew more often than the lease asks, to notice a cancellation sooner")
    plan_create = commands.add_parser("execution-plan-create")
    plan_create.add_argument("--project", required=True)
    plan_create.add_argument("--file", required=True)
    plan_create.add_argument("--idempotency-key", required=True)
    plan_get = commands.add_parser("execution-plan")
    plan_get.add_argument("id")
    execution_start = commands.add_parser("execution-start")
    execution_start.add_argument("--project", required=True)
    execution_start.add_argument("--plan", required=True)
    execution_start.add_argument("--idempotency-key", required=True)
    execution_cancel = commands.add_parser("execution-cancel")
    execution_cancel.add_argument("id")
    for command in (discover, evaluate, result, investigation, inv_create, inv_update, traces, trace, execution, execution_import, runner_capabilities, runner_fixture, plan_create, plan_get, execution_start, execution_cancel):
        command.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    is_runner = args.command in {"runner-capabilities", "runner-fixture"}
    credential_name = "EVALOPS_RUNNER_KEY" if is_runner else "EVALOPS_API_KEY"
    key = os.environ.get(credential_name)
    if not key:
        print(f"{credential_name} is required", file=sys.stderr)
        return 2
    api_url = os.environ.get("EVALOPS_API_URL", "http://localhost:8000/v1")
    client = RunnerClient(runner_key=key, api_url=api_url) if is_runner else Client(api_key=key, api_url=api_url)
    try:
        if args.command == "runner-capabilities":
            output = client.capabilities(args.id)
        elif args.command == "runner-fixture":
            try:
                result = run_fixture(client, args.id, args.fixture, args.evidence_dir, isolation=args.isolation, image=args.image, heartbeat_s=args.heartbeat_s)
            except (OSError, ValueError, RuntimeError) as error:
                print(error, file=sys.stderr)
                return 2
            print(json.dumps(result or {"lease": None}, ensure_ascii=False))
            return 0 if result is None or (result["accepted"] and result["status"] == "succeeded") else 1
        elif args.command == "discover":
            output = client.discover(args.project)
        elif args.command == "evaluate":
            output = client.evaluate(args.project, args.prediction_set, idempotency_key=args.idempotency_key or str(uuid.uuid4()), evaluator=args.evaluator.split("@")[0])
        elif args.command == "execution-plan":
            output = client.get_execution_plan(args.id)
        elif args.command == "execution-start":
            output = client.enqueue_execution(args.project, args.plan, idempotency_key=args.idempotency_key)
        elif args.command == "execution-cancel":
            output = client.cancel_execution(args.id)
        elif args.command == "traces":
            output = client.list_traces(
                args.project, environment=args.environment, limit=args.limit,
                conversation_id=args.conversation, cursor=args.cursor,
            )
        elif args.command == "trace":
            output = client.get_trace_evidence(args.id)
        elif args.command == "execution":
            output = client.get_execution(args.id)
        elif args.command == "investigation":
            output = client.investigation_history(args.id) if args.history else client.get_investigation(args.id)
        elif args.command in {"investigation-create", "investigation-update", "execution-import", "execution-plan-create"}:
            try:
                with open(args.file, encoding="utf-8") as stream:
                    state = json.load(stream)
            except (OSError, UnicodeError, json.JSONDecodeError):
                print("Cannot read the JSON file", file=sys.stderr)
                return 2
            if not isinstance(state, dict):
                print("JSON input must be an object", file=sys.stderr)
                return 2
            if args.command == "execution-plan-create":
                output = client.create_execution_plan(args.project, state, idempotency_key=args.idempotency_key)
            elif args.command == "execution-import":
                output = client.import_execution(args.project, state, idempotency_key=args.idempotency_key)
            elif args.command == "investigation-create":
                output = client.create_investigation(args.project, {"environment": args.environment, "state": state}, idempotency_key=args.idempotency_key)
            else:
                output = client.update_investigation(args.id, state, revision=args.revision, idempotency_key=args.idempotency_key)
        else:
            output = client.task_result(args.id)
            output["metrics"] = client.task_metrics(args.id)["data"]
        print(json.dumps(output, ensure_ascii=False, allow_nan=False))
        if getattr(args, "fail_on_decision", False):
            return 3 if output.get("decision") == "fail" else 4 if output.get("decision") in ("review", "inconclusive") else 0
        return 0
    except httpx.HTTPStatusError as exc:
        print(f"API returned HTTP {exc.response.status_code}", file=sys.stderr)
        return 2 if exc.response.status_code == 422 else 1
    except (httpx.TransportError, ValueError):
        print("Request failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
