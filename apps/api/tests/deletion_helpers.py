"""One synthetic row in every table that can belong to a project or an organization (D3)."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app import models as m
from app.config import exports_dir
from app.security import generate_api_key, hash_api_key
from app.workers.deletion_worker import run_deletions_job
from retention_helpers import add_trace, headers

JAN, MAR = datetime(2026, 1, 31, 23, 30, tzinfo=timezone.utc), datetime(2026, 3, 5, tzinfo=timezone.utc)
LABEL = {"label_schema_version": 1, "access_revision": 1, "origin_environments": ["prod"], "allowed_environments": ["prod"]}
SECRET = "conteúdo privado"
KEYS: dict[str, str] = {}

# What a finished deletion leaves for each project, by table: the financial record, guarded rows and their parents.
KEPT = {"executions", "execution_attempts", "execution_leases", "execution_late_reports", "execution_ledger_entries",
        "execution_reconciliations", "execution_reservations", "project_execution_accounts", "runners", "runner_credentials", "projects"}


def fill(env, project, org):
    """Content of ``project`` with every ID starting with the project's, so a row tells whose it is."""
    p = project
    add_trace(env, f"{p}-t1", project=p, costs=[(JAN, "0.123456"), (MAR, "1.5"), (MAR, None)])
    add_trace(env, f"{p}-t2", project=p, age_days=1, deleted_at=MAR)
    raw, prefix = generate_api_key("prod")
    KEYS[p] = raw
    (exports_dir() / f"{p}-export.jsonl").write_text(SECRET)
    with env.factory() as db:
        def add(*rows):
            for row in rows:  # one flush per row keeps parents before children
                db.add(row)
                db.flush()

        add(m.ServicePrincipal(id=f"{p}-principal", project_id=p, name="ci", owner_user_id="owner"),
            m.ApiKey(id=f"{p}-key", project_id=p, prefix=prefix, hash=hash_api_key(raw), name="k", environment="prod", scopes="ingest,read,evaluate"),
            m.ApiKey(id=f"{p}-robot", project_id=p, prefix="robot", hash="x", name="k", environment="prod", service_principal_id=f"{p}-principal"),
            m.QualityGateConfig(project_id=p, min_score=1, max_ungrounded_rate=1, max_avg_cost_usd=1, max_p95_ms=1, require_zero_critical=True),
            m.EvaluationSamplingConfig(project_id=p, enabled=False, percentage=0, rubric_id=f"r-{p}", rubric_version=1),
            m.Notification(id=f"{p}-quota", project_id=p, kind="warn", title="Cota", meta={"scope": "organization"}),
            m.ExportJob(id=f"{p}-export", project_id=p, status="completed", created_by="owner"),
            m.Prompt(id=f"{p}-prompt", project_id=p, slug="prompt"),
            m.PromptVersion(id=f"{p}-prompt-v1", prompt_id=f"{p}-prompt", version=1, template=SECRET, created_by="owner"),
            m.Dataset(id=f"{p}-data", project_id=p, slug="data"),
            m.DatasetItem(id=f"{p}-item", dataset_id=f"{p}-data", input={"text": SECRET}),
            m.DatasetSnapshot(id=f"{p}-snap", project_id=p, access_label=LABEL, dataset_id=f"{p}-data", content_hash="h", item_count=1,
                              content=SECRET, created_by="owner"),
            m.SnapshotItem(snapshot_id=f"{p}-snap", sample_id="s1", content={"text": SECRET}),
            m.ModelVersion(id=f"{p}-model", project_id=p, access_label=LABEL, name="m", version_ref="1", content_hash="h", content={}),
            m.PredictionSet(id=f"{p}-pset", project_id=p, access_label=LABEL, snapshot_id=f"{p}-snap", model_version_id=f"{p}-model",
                            environment="prod", content_hash="h", producer_manifest={}),
            m.Prediction(set_id=f"{p}-pset", sample_id="s1", snapshot_id=f"{p}-snap", content={"text": SECRET}),
            m.TaskEvaluation(id=f"{p}-teval", project_id=p, access_label=LABEL, prediction_set_id=f"{p}-pset", environment="prod",
                             status="succeeded", decision="pass", decision_reasons=[], result={}, created_by="owner"),
            m.MetricFact(id=f"{p}-metric", task_evaluation_id=f"{p}-teval", definition_id="d", definition_version="1", scope="all",
                         scope_key="", content={}),
            m.Experiment(id=f"{p}-exp", project_id=p, name="e", dataset_id=f"{p}-data", rubric_id=f"r-{p}"),
            m.Experiment(id=f"{p}-cmp", project_id=p, name="c", dataset_id=f"{p}-data", kind="task_comparison", snapshot_id=f"{p}-snap"),
            m.ExperimentRun(id=f"{p}-run1", project_id=p, experiment_id=f"{p}-exp", status="completed", created_at=JAN,
                            by_variant={"a": {"total_cost_usd": 0.25}, "b": {"total_cost_usd": "0.000001"}, "c": {}}),
            m.ExperimentRun(id=f"{p}-run2", project_id=p, experiment_id=f"{p}-cmp", kind="task_comparison", status="completed",
                            decision="pass", created_at=MAR, by_variant={}),
            m.ExperimentRunEvaluation(project_id=p, run_id=f"{p}-run2", variant_name="a", task_evaluation_id=f"{p}-teval"),
            m.Investigation(id=f"{p}-inv", project_id=p, environment="prod", revision=1, state={"note": SECRET}, access_label=LABEL),
            m.InvestigationRevision(id=f"{p}-inv-r1", investigation_id=f"{p}-inv", project_id=p, environment="prod", revision=1,
                                    state={"note": SECRET}, access_label=LABEL, author_kind="user", author_id="owner"),
            m.TaskReceipt(id=f"{p}-receipt", project_id=p, actor_id="owner", method="POST", path="/x", key="k", body_hash="h",
                          resource_ref="dataset:x", response_snapshot={"text": SECRET}),
            m.ExecutionPolicyRevision(id=f"{p}-policy", project_id=p, version=1, content={}, content_hash="h", access_label=LABEL, created_by="owner"))
        for name in ("used", "idle"):  # only a runner that held a lease is part of the record
            add(m.Runner(id=f"{p}-runner-{name}", project_id=p, name=name, owner_user_id="owner", capabilities={}, access_label=LABEL),
                m.RunnerCredential(id=f"{p}-cred-{name}", runner_id=f"{p}-runner-{name}", project_id=p, prefix="prefix", hash="hash",
                                   expires_at=MAR + timedelta(days=3650)))
        add(m.ExecutionPlan(id=f"{p}-plan", project_id=p, environment="dev", runner_id=f"{p}-runner-used", policy_revision_id=f"{p}-policy",
                            organization_budget_revision_id=f"budget-{org}", manifest_content=SECRET, manifest_hash="h", access_label=LABEL,
                            created_by="owner"),
            m.Execution(id=f"{p}-exec", project_id=p, environment="dev", origin="controlled_runner", mode="fixture", status="uncertain",
                        manifest_hash="h", manifest_content=SECRET, access_label=LABEL, created_by="owner"),
            m.Execution(id=f"{p}-bare", project_id=p, environment="dev", mode="fixture", status="succeeded",
                        manifest_hash="h", manifest_content=SECRET, access_label=LABEL, created_by="owner"),
            m.ExecutionSchedule(execution_id=f"{p}-exec", project_id=p, plan_id=f"{p}-plan", actor_context={}),
            m.ExecutionReservation(execution_id=f"{p}-exec", project_id=p, organization_id=org, period="2026-03", reserved_units=10,
                                   spent_units=7, slots=1, active=False, state="settled", settled_at=MAR),
            m.ExecutionLease(execution_id=f"{p}-exec", project_id=p, attempt_id=f"{p}-attempt", runner_id=f"{p}-runner-used",
                             credential_id=f"{p}-cred-used", claim_key="c", token_hash="t", state="expired", expires_at=MAR, ended_at=MAR),
            m.ExecutionAttempt(id=f"{p}-attempt", execution_id=f"{p}-exec", project_id=p, environment="dev", attempt_number=1,
                               result_hash="h", result_content=SECRET, access_label=LABEL),
            m.ExecutionLateReport(id=f"{p}-late", execution_id=f"{p}-exec", project_id=p, attempt_id=f"{p}-attempt", reason="late",
                                  content=SECRET, content_hash="h"),
            m.ExecutionLedgerEntry(id=f"{p}-ledger", execution_id=f"{p}-exec", project_id=p, organization_id=org, period="2026-03",
                                   kind="settle", event_key="settle", amount_units=7, measurement_source="m", pricing_version="1", actor_id="owner"),
            m.ExecutionReconciliation(id=f"{p}-reconciliation", execution_id=f"{p}-exec", project_id=p, amount_units=7, reason=SECRET, created_by="owner"),
            m.ProjectExecutionAccount(project_id=p, period="2026-03", spent_units=7))
        for index, (kind, target, payload) in enumerate((
            ("project", p, {"changes": SECRET}), ("trace", f"{p}-t1", {"note": SECRET}), ("rubric", f"r-{p}", {}),
            ("evaluation_run", "gone", {"trace_id": f"{p}-t1", "rubric_id": f"r-{p}"}), ("rubric_version", "gone", {"rubric_id": f"r-{p}"}),
            ("prompt_version", "gone", {"prompt_id": f"{p}-prompt"}), ("experiment_run", "gone", {"experiment_id": f"{p}-exp"}),
            ("api_key", "gone", {"project_id": p, "key_name": SECRET}), ("trace", "purged by retention", {"project_id": p}),
        )):
            add(m.AuditLog(id=f"{p}-audit{index}", organization_id=org, actor_user_id="owner", action="x", target_type=kind,
                           target_id=target, payload=payload))
        db.commit()


def fill_organization(env, org):
    """What belongs to the organization itself. Call before ``fill``: plans cite the budget."""
    with env.factory() as db:
        for plan in ("shared", f"org-{org}"):
            if db.query(m.Plan).filter_by(code=plan).first() is None:
                db.add(m.Plan(id=f"plan-{plan}", code=plan, name=plan))
        db.flush()
        db.add_all([
            m.Subscription(id=f"sub-{org}", organization_id=org, plan_id=f"plan-org-{org}"),
            m.OrganizationInvitation(id=f"inv-{org}", organization_id=org, email="guest@example.invalid", role="member", status="sent",
                                     token_hash=f"token-{org}", invited_by_user_id="owner", expires_at=MAR + timedelta(days=3650)),
            m.OrganizationExecutionBudgetRevision(id=f"budget-{org}", organization_id=org, version=1, content={}, content_hash="h", created_by="owner"),
            m.OrganizationExecutionAccount(organization_id=org, period="2026-03", spent_units=14),
            m.UsageCounter(id=f"counter-{org}", organization_id=org, period="2026-03", traces_ingested=3, evaluations_run=7, cost_usd=4,
                           replay_cost_usd=Decimal("0.5"), purged_evaluation_cost_usd=Decimal("0.01")),
            m.AuditLog(id=f"audit-{org}", organization_id=org, actor_user_id="owner", action="membership.updated", target_type="membership",
                       target_id="member", payload={}),
            m.AuditLog(id=f"audit-budget-{org}", organization_id=org, actor_user_id="owner", action="execution.organization_budget.updated",
                       target_type="orgbudget", target_id=f"budget-{org}", payload={"project_id": "p1" if org == "org" else "pf"}),
        ])
        db.commit()


def fill_everything(env, tmp_path, monkeypatch):
    monkeypatch.setenv("EVALOPS_EXPORTS_DIR", str(tmp_path / "exports"))
    for org in ("org", "foreign"):
        fill_organization(env, org)
    for project, org in (("p1", "org"), ("p2", "org"), ("pf", "foreign")):
        fill(env, project, org)


def request(env, project="p1", *, org=None, user="owner", slug=None):
    path = f"/v1/organizations/{org}/deletion" if org else f"/v1/projects/{project}/deletion"
    return env.client.post(path, headers=headers(user), json={"confirm_slug": slug or org or project})


def accept(env, project="p1", **options):
    response = request(env, project, **options)
    assert response.status_code == 202, response.text
    return response.json()["deletion_id"]


def work(env):
    """One tick of the worker cron."""
    return asyncio.run(run_deletions_job({"db_session_factory": env.factory}))
