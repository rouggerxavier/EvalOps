from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.domain.services.audit_service import record_audit
from app.domain.rubrics.resolver import build_trace_context
from app.domain.services.eval_service import (
    judge_budget_status,
    rubric_uses_llm_judge,
)
from app.domain.services.experiment_service import (
    ExperimentBudgetError,
    ExperimentValidationError,
    execute_experiment,
    validate_variants,
)
from app.ownership import (
    Actor,
    actor_access,
    load_dataset as _dataset_or_404_base,
    load_experiment as _experiment_or_404_base,
    load_project as _project_or_404_base,
    load_prompt as _prompt_or_404_base,
)
from app.models import (
    Dataset,
    DatasetItem,
    Experiment,
    ExperimentRun,
    Project,
    Prompt,
    PromptVersion,
    Rubric,
    RubricVersion,
    Span,
    Trace,
    User,
    utcnow,
)
from app.schemas import (
    DatasetBuildFromTraces,
    DatasetCreate,
    DatasetItemOut,
    DatasetItemsCreate,
    DatasetOut,
    ExperimentCreate,
    ExperimentOut,
    ExperimentRunOut,
    ExperimentRunRequest,
    PromptCreate,
    PromptOut,
    PromptUsageOut,
    PromptVersionCreate,
    PromptVersionOut,
)
from app.safe_errors import safe_message
from app.security import new_id

router = APIRouter(prefix="/v1")


# Ownership is centralised in app.ownership. These keep the
# (id, user_id, db) call shape the handlers below already use.

def _project_or_404(project_id: str, user_id: Actor, db: Session, permission: str = "read") -> Project:
    return _project_or_404_base(db, user_id, project_id, permission)


def _prompt_or_404(prompt_id: str, user_id: Actor, db: Session, permission: str = "read") -> Prompt:
    return _prompt_or_404_base(db, user_id, prompt_id, permission)


def _dataset_or_404(dataset_id: str, user_id: str, db: Session, permission: str = "read") -> Dataset:
    return _dataset_or_404_base(db, user_id, dataset_id, permission)


def _experiment_or_404(experiment_id: str, user_id: str, db: Session, permission: str = "read") -> Experiment:
    return _experiment_or_404_base(db, user_id, experiment_id, permission)


@router.get("/projects/{project_id}/prompts")
def list_prompts(
    project_id: str,
    actor: Actor = Depends(actor_access("read")),
    db: Session = Depends(get_db),
) -> dict:
    _project_or_404(project_id, actor, db)
    rows = db.query(Prompt).filter(Prompt.project_id == project_id).order_by(Prompt.created_at.desc()).all()
    return {"data": [PromptOut.model_validate(row).model_dump() for row in rows]}


@router.post("/projects/{project_id}/prompts", status_code=status.HTTP_201_CREATED)
def create_prompt(
    project_id: str,
    payload: PromptCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    project = _project_or_404(project_id, user.id, db, "write")
    existing = (
        db.query(Prompt)
        .filter(Prompt.project_id == project_id, Prompt.slug == payload.slug)
        .one_or_none()
    )
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="prompt_slug_taken")

    prompt = Prompt(
        id=new_id("pmt"),
        project_id=project_id,
        slug=payload.slug,
        description=payload.description,
        current_version=1,
    )
    db.add(prompt)
    db.flush()

    version = PromptVersion(
        id=new_id("pmv"),
        prompt_id=prompt.id,
        version=1,
        template=payload.template,
        variables=payload.variables,
        metadata_json=payload.metadata,
        changelog=payload.changelog,
        created_by=user.id,
    )
    db.add(version)
    record_audit(
        db, "prompt_version.created",
        organization_id=project.organization_id,
        actor_user_id=user.id,
        target_type="prompt_version",
        target_id=version.id,
        payload={"prompt_id": prompt.id, "prompt_slug": prompt.slug, "version": 1},
    )
    db.commit()
    db.refresh(prompt)
    db.refresh(version)
    return {
        "prompt": PromptOut.model_validate(prompt).model_dump(),
        "version": PromptVersionOut.model_validate(version).model_dump(),
    }


@router.get("/prompts/{prompt_id}")
def get_prompt(
    prompt_id: str,
    actor: Actor = Depends(actor_access("read")),
    db: Session = Depends(get_db),
) -> dict:
    prompt = _prompt_or_404(prompt_id, actor, db)
    return PromptOut.model_validate(prompt).model_dump()


@router.get("/prompts/{prompt_id}/versions")
def list_prompt_versions(
    prompt_id: str,
    actor: Actor = Depends(actor_access("read")),
    db: Session = Depends(get_db),
) -> dict:
    _prompt_or_404(prompt_id, actor, db)
    rows = (
        db.query(PromptVersion)
        .filter(PromptVersion.prompt_id == prompt_id)
        .order_by(PromptVersion.version.asc())
        .all()
    )
    return {"data": [PromptVersionOut.model_validate(row).model_dump() for row in rows]}


@router.get("/prompts/{prompt_id}/usage", response_model=PromptUsageOut)
def get_prompt_usage(
    prompt_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    actor: Actor = Depends(actor_access("read")),
    db: Session = Depends(get_db),
) -> dict:
    prompt = _prompt_or_404(prompt_id, actor, db)
    versions = (
        db.query(PromptVersion)
        .filter(PromptVersion.prompt_id == prompt.id)
        .order_by(PromptVersion.version.asc())
        .all()
    )
    refs_list = sorted({prompt.id, prompt.slug, *(v.id for v in versions), *(f"{prompt.slug}@{v.version}" for v in versions)})

    meta_ref_expr = func.coalesce(
        Trace.metadata_json["prompt_ref"].as_string(),
        Trace.metadata_json["prompt_version_ref"].as_string(),
        Trace.metadata_json["prompt_id"].as_string(),
    )
    span_trace_ids = select(Span.trace_id).where(Span.prompt_version_ref.in_(refs_list))
    base_filter = and_(
        Trace.project_id == prompt.project_id,
        Trace.deleted_at.is_(None),
        or_(
            Trace.id.in_(span_trace_ids),
            meta_ref_expr.in_(refs_list),
        ),
    )

    usage_count = db.query(func.count(Trace.id)).filter(base_filter).scalar() or 0

    trace_rows = (
        db.query(Trace, meta_ref_expr.label("meta_ref"))
        .filter(base_filter)
        .order_by(Trace.created_at.desc())
        .limit(limit)
        .all()
    )
    trace_ids = [trace.id for trace, _ in trace_rows]

    span_refs: dict[str, str] = {}
    if trace_ids:
        span_pairs = (
            db.query(Span.trace_id, Span.prompt_version_ref)
            .filter(Span.trace_id.in_(trace_ids), Span.prompt_version_ref.in_(refs_list))
            .all()
        )
        for trace_id, ref in span_pairs:
            span_refs.setdefault(trace_id, ref)

    traces = [
        {
            "trace_id": trace.id,
            "name": trace.name,
            "service": trace.service,
            "environment": trace.environment,
            "status": trace.status,
            "prompt_version_ref": span_refs.get(trace.id) or meta_ref,
            "used_at": trace.created_at,
        }
        for trace, meta_ref in trace_rows
    ]
    return {
        "prompt_id": prompt.id,
        "usage_count": int(usage_count),
        "usage_count_truncated": len(traces) < int(usage_count),
        "traces": traces,
    }


@router.post("/prompts/{prompt_id}/versions", status_code=status.HTTP_201_CREATED)
def create_prompt_version(
    prompt_id: str,
    payload: PromptVersionCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    prompt = _prompt_or_404(prompt_id, user.id, db, "write")
    version_num = int(prompt.current_version) + 1
    row = PromptVersion(
        id=new_id("pmv"),
        prompt_id=prompt.id,
        version=version_num,
        template=payload.template,
        variables=payload.variables,
        metadata_json=payload.metadata,
        changelog=payload.changelog,
        created_by=user.id,
    )
    db.add(row)
    prompt.current_version = version_num
    db.add(prompt)
    _pv_project = db.get(Project, prompt.project_id)
    record_audit(
        db, "prompt_version.created",
        organization_id=_pv_project.organization_id if _pv_project else None,
        actor_user_id=user.id,
        target_type="prompt_version",
        target_id=row.id,
        payload={"project_id": prompt.project_id, "prompt_id": prompt.id, "version": version_num},
    )
    db.commit()
    db.refresh(row)
    return {"version": PromptVersionOut.model_validate(row).model_dump(), "prompt_version": version_num}


@router.get("/projects/{project_id}/datasets")
def list_datasets(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    _project_or_404(project_id, user.id, db)
    rows = db.query(Dataset).filter(Dataset.project_id == project_id).order_by(Dataset.created_at.desc()).all()
    from app.domain.tasks.service import serialize
    return {"data": [{**serialize(row), "source": row.source} if row.task_type != "text" else DatasetOut.model_validate(row).model_dump() for row in rows]}


def create_dataset(
    project_id: str,
    payload: DatasetCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DatasetOut:
    ds_project = _project_or_404(project_id, user.id, db, "write")
    existing = (
        db.query(Dataset)
        .filter(Dataset.project_id == project_id, Dataset.slug == payload.slug)
        .one_or_none()
    )
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="dataset_slug_taken")
    row = Dataset(
        id=new_id("dts"),
        project_id=project_id,
        slug=payload.slug,
        description=payload.description,
        source=payload.source,
    )
    db.add(row)
    record_audit(
        db, "dataset.created",
        organization_id=ds_project.organization_id,
        actor_user_id=user.id,
        target_type="dataset",
        target_id=row.id,
        payload={"slug": payload.slug, "project_id": project_id},
    )
    db.commit()
    db.refresh(row)
    return DatasetOut.model_validate(row)


@router.post("/datasets/{dataset_id}/items", status_code=status.HTTP_201_CREATED)
def create_dataset_items(
    dataset_id: str,
    payload: DatasetItemsCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    dataset = _dataset_or_404(dataset_id, user.id, db, "write")
    if dataset.task_type != "text":
        raise HTTPException(409, "task_dataset_requires_case_endpoint")
    if not payload.items:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="items_required")
    current_count = db.query(DatasetItem).filter(DatasetItem.dataset_id == dataset_id).count()
    created = 0
    for idx, item in enumerate(payload.items):
        row = DatasetItem(
            id=new_id("dsi"),
            dataset_id=dataset_id,
            ord=current_count + idx,
            input=item.input,
            expected_output=item.expected_output,
            metadata_json=item.metadata,
        )
        db.add(row)
        created += 1
    db.commit()
    return {"created": created}


@router.get("/datasets/{dataset_id}/items")
def list_dataset_items(
    dataset_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    _dataset_or_404(dataset_id, user.id, db)
    rows = (
        db.query(DatasetItem)
        .filter(DatasetItem.dataset_id == dataset_id)
        .order_by(DatasetItem.ord.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return {"data": [DatasetItemOut.model_validate(row).model_dump() for row in rows]}


@router.post("/datasets/{dataset_id}/build-from-traces", status_code=status.HTTP_202_ACCEPTED)
def build_dataset_from_traces(
    dataset_id: str,
    payload: DatasetBuildFromTraces,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    dataset = _dataset_or_404(dataset_id, user.id, db, "write")
    if dataset.task_type != "text":
        raise HTTPException(409, "trace_build_requires_text_dataset")
    query = db.query(Trace).filter(
        Trace.project_id == dataset.project_id,
        Trace.deleted_at.is_(None),
    )
    if payload.environment:
        query = query.filter(Trace.environment == payload.environment)
    if payload.status:
        query = query.filter(Trace.status == payload.status)
    if payload.name_contains:
        query = query.filter(Trace.name.ilike(f"%{payload.name_contains}%"))
    traces = query.order_by(Trace.created_at.desc()).limit(payload.limit).all()

    current_count = db.query(DatasetItem).filter(DatasetItem.dataset_id == dataset.id).count()
    created = 0
    for idx, trace in enumerate(traces):
        spans = db.query(Span).filter(Span.trace_id == trace.id).order_by(Span.started_at.asc()).all()
        first_span = next((span for span in spans if span.messages_in), None)
        input_payload = {
            "messages": first_span.messages_in if first_span and first_span.messages_in else [],
            "trace": {
                "name": trace.name,
                "environment": trace.environment,
                "tags": trace.tags,
            },
        }
        observed_output = build_trace_context(trace, spans)["trace"]["output"]["text"]
        # Observed model output is evidence, never an automatically reviewed reference.
        expected_output = None
        row = DatasetItem(
            id=new_id("dsi"),
            dataset_id=dataset.id,
            ord=current_count + idx,
            input=input_payload,
            expected_output=expected_output,
            metadata_json={"source_trace_id": trace.id, "source": "traces", "observed_output": observed_output,
                           "evalops_case": {"schema_version": 1, "sample_id": trace.id, "reference_status": "draft", "revision": 1, "source_refs": [f"trace:{trace.id}"]}},
        )
        db.add(row)
        created += 1
    db.commit()
    return {"created": created, "dataset_id": dataset.id}


def list_experiments(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    _project_or_404(project_id, user.id, db)
    rows = db.query(Experiment).filter(Experiment.project_id == project_id, Experiment.kind == "legacy_synthetic").order_by(Experiment.created_at.desc()).all()
    return {"data": [ExperimentOut.model_validate(row).model_dump() for row in rows]}


def create_experiment(
    project_id: str,
    payload: ExperimentCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ExperimentOut:
    _project_or_404(project_id, user.id, db, "write")
    dataset = _dataset_or_404(payload.dataset_id, user.id, db, "write")
    rubric = db.get(Rubric, payload.rubric_id)
    if not rubric or rubric.project_id != project_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    if dataset.project_id != project_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")
    if dataset.task_type != "text":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="experiment_requires_text_dataset")
    variants_dump = [variant.model_dump() for variant in payload.variants]
    try:
        validate_variants(variants_dump, payload.baseline_variant)
    except ExperimentValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=safe_message(exc, fallback="invalid_experiment", context="validate_variants"),
        )
    row = Experiment(
        id=new_id("exp"),
        project_id=project_id,
        name=payload.name,
        dataset_id=payload.dataset_id,
        rubric_id=payload.rubric_id,
        variants=variants_dump,
        pass_criteria=payload.pass_criteria,
        baseline_variant=payload.baseline_variant,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return ExperimentOut.model_validate(row)


@router.post("/experiments/{experiment_id}/run", status_code=status.HTTP_202_ACCEPTED)
def run_experiment(
    experiment_id: str,
    payload: ExperimentRunRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    experiment = _experiment_or_404(experiment_id, user.id, db, "write")
    if experiment.kind != "legacy_synthetic":
        raise HTTPException(409, "comparison_endpoint_required")
    if db.get(Dataset, experiment.dataset_id).task_type != "text":
        raise HTTPException(409, "experiment_requires_text_dataset")

    # Fix-7B.5 (A-08): mirror the evaluation route's judge budget gate so an
    # experiment whose rubric uses llm_judge cannot bypass the plan budget.
    # Pre-check at 402 before any ExperimentRun row or LLM spend.
    rubric = db.get(Rubric, experiment.rubric_id)
    if rubric is not None:
        rubric_version_row = (
            db.query(RubricVersion)
            .filter(
                RubricVersion.rubric_id == rubric.id,
                RubricVersion.version == rubric.current_version,
            )
            .one_or_none()
        )
        if rubric_version_row is not None and rubric_uses_llm_judge(
            rubric_version_row.id, db
        ):
            has_budget, spent, budget = judge_budget_status(
                experiment.project_id, db
            )
            if not has_budget:
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail={
                        "error": "judge_budget_exhausted",
                        "spent_usd": round(spent, 6),
                        "budget_usd": round(budget, 6),
                    },
                )

    run = ExperimentRun(
        id=new_id("exr"),
        experiment_id=experiment.id,
        project_id=experiment.project_id,
        status="running",
        triggered_by=payload.triggered_by,
        started_at=utcnow(),
        by_variant={},
        comparisons={},
        criteria_failures=[],
        run_metadata={},
    )
    db.add(run)
    db.flush()
    try:
        result = execute_experiment(experiment, db)
        run.status = "completed"
        run.passed = bool(result["passed"])
        run.by_variant = result["by_variant"]
        run.comparisons = result["comparisons"]
        run.criteria_failures = result["criteria_failures"]
        run.run_metadata = result["run_metadata"]
    except (ValueError, ExperimentValidationError, ExperimentBudgetError) as exc:
        # ExperimentBudgetError carries only the stable code
        # "judge_budget_exhausted" — safe to surface, no stack/SQL/path.
        run.status = "error"
        run.passed = False
        run.run_metadata = {
            "error": safe_message(exc, fallback="experiment_failed", context="experiment_run")
        }
    run.completed_at = utcnow()
    db.add(run)
    _exp_project = db.get(Project, experiment.project_id)
    record_audit(
        db, "experiment.run",
        organization_id=_exp_project.organization_id if _exp_project else None,
        actor_user_id=user.id,
        target_type="experiment_run",
        target_id=run.id,
        payload={"experiment_id": experiment.id, "status": run.status, "passed": run.passed},
    )
    db.commit()
    db.refresh(run)
    return {"run_id": run.id, "status": run.status, "passed": run.passed}


def list_experiment_runs(
    experiment_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    experiment = _experiment_or_404(experiment_id, user.id, db)
    if experiment.kind != "legacy_synthetic":
        raise HTTPException(409, "task_view_required")
    rows = (
        db.query(ExperimentRun)
        .filter(ExperimentRun.experiment_id == experiment.id)
        .order_by(ExperimentRun.created_at.desc())
        .limit(limit)
        .all()
    )
    return {"data": [ExperimentRunOut.model_validate(row).model_dump() for row in rows]}


def get_experiment_run(
    experiment_id: str,
    run_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    experiment = _experiment_or_404(experiment_id, user.id, db)
    if experiment.kind != "legacy_synthetic":
        raise HTTPException(409, "task_view_required")
    run = db.get(ExperimentRun, run_id)
    if not run or run.experiment_id != experiment.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    return {"run": ExperimentRunOut.model_validate(run).model_dump()}
