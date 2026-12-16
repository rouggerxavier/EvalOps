"use server";

import { createHash } from "node:crypto";
import { redirect } from "next/navigation";
import { revalidatePath } from "next/cache";
import { getSession } from "@/lib/auth";
import { resolveProject, taskWrite, taskRead } from "@/lib/api";
import { sanitizeApiError } from "@/lib/safe-error";

/**
 * One submit writes several resources. The key follows the content, so that trying again resumes after the ones
 * already saved, and a corrected file or name is a new write instead of a conflict with the failed attempt.
 */
function stepWriter(form: FormData) {
  const operation = String(form.get("operation"));
  if (!/^[a-f0-9-]{36}$/.test(operation)) throw new Error("Operação inválida.");
  return <T,>(path: string, payload: unknown, step: string) =>
    taskWrite<T>(path, payload, `${operation}:${step}:${createHash("sha256").update(JSON.stringify(payload)).digest("hex").slice(0, 32)}`);
}

export async function importRegression(previous: { error?: string }, form: FormData): Promise<{ error?: string }> {
  return importOffline(previous, form, "regression");
}
export async function importClassification(previous: { error?: string }, form: FormData): Promise<{ error?: string }> {
  return importOffline(previous, form, "classification");
}
async function importOffline(_previous: { error?: string }, form: FormData, task: "regression" | "classification"): Promise<{ error?: string }> {
  const org = String(form.get("org") ?? "");
  const project = String(form.get("project") ?? "");
  const path = `/o/${encodeURIComponent(org)}/p/${encodeURIComponent(project)}/evaluations/tasks`;
  let id: string;
  try {
    if (!(await getSession())) throw new Error("Autentique-se para importar.");
    const resolved = await resolveProject(org, project);
    const capabilities = await taskRead<{ permissions: string[] }>(`/projects/${resolved.project_id}/capabilities`);
    if (!capabilities.permissions.includes("write")) throw new Error("Sem permissão de escrita.");
    const environment = String(form.get("environment"));
    if (!["dev", "staging", "prod"].includes(environment)) throw new Error("Ambiente inválido.");
    const write = stepWriter(form);
    const data = JSON.parse(String(form.get("rows")));
    const access = { environment };
    const existingSnapshot = String(form.get("snapshot_id") ?? "");
    let snapshot: { id: string };
    if (existingSnapshot) {
      snapshot = await taskRead<{ id: string; project_id: string }>(`/dataset-snapshots/${encodeURIComponent(existingSnapshot)}`);
      if ((snapshot as { project_id?: string }).project_id !== resolved.project_id) throw new Error("Snapshot não pertence ao projeto.");
    } else {
    const dataset = await write<{ id: string }>(`/projects/${resolved.project_id}/datasets`, {
      slug: String(form.get("slug")), task_type: task,
      task_schema: task === "regression" ? { task_type: task, target: { name: String(form.get("target")), unit: String(form.get("unit")) } } : { task_type: task, label_set: JSON.parse(String(form.get("labels"))), positive_label: String(form.get("positive_label")) || null, segments: JSON.parse(String(form.get("segments") || "[]")) }, access,
      items: data.items,
    }, "dataset");
    snapshot = await write<{ id: string }>(`/datasets/${dataset.id}/snapshots`, { environment }, "snapshot");
    }
    const existingModel = String(form.get("model_version_id") ?? "");
    const model = existingModel ? { id: existingModel } : await write<{ id: string }>(`/projects/${resolved.project_id}/model-versions`, {
      model: { name: String(form.get("model")), version_ref: String(form.get("version")), task_type: task }, access,
    }, "model");
    const predictions = await write<{ id: string }>(`/projects/${resolved.project_id}/prediction-sets`, {
      snapshot_id: snapshot.id, model_version_id: model.id, environment, rows: data.rows,
    }, "predictions");
    const evaluation = await write<{ id: string }>(`/projects/${resolved.project_id}/task-evaluations`, {
      prediction_set_id: predictions.id, evaluator: { id: `${task}.standard`, version: "1", config: {} },
    }, "evaluation");
    id = evaluation.id;
    revalidatePath(path);
  } catch (error) {
    const message = sanitizeApiError(error instanceof Error ? error.message : "Falha ao importar avaliação offline.");
    return { error: message };
  }
  redirect(`${path}/${encodeURIComponent(id)}`);
}

export async function compareRegression(_previous: { error?: string }, form: FormData): Promise<{ error?: string }> {
  const org = String(form.get("org"));
  const project = String(form.get("project"));
  const path = `/o/${encodeURIComponent(org)}/p/${encodeURIComponent(project)}/evaluations/tasks`;
  let experimentId: string;
  let runId: string;
  try {
    if (!(await getSession())) throw new Error("Autentique-se para comparar.");
    const resolved = await resolveProject(org, project);
    const baseline = await taskRead<import("@/lib/types/task-types").TaskEvaluation>(`/task-evaluations/${encodeURIComponent(String(form.get("baseline")))}`);
    const candidate = await taskRead<import("@/lib/types/task-types").TaskEvaluation>(`/task-evaluations/${encodeURIComponent(String(form.get("candidate")))}`);
    if (baseline.project_id !== resolved.project_id || candidate.project_id !== resolved.project_id) throw new Error("Avaliação não pertence ao projeto.");
    const left = await taskRead<{ model_version_id: string }>(`/prediction-sets/${baseline.prediction_set_id}`);
    const right = await taskRead<{ model_version_id: string }>(`/prediction-sets/${candidate.prediction_set_id}`);
    const snapshot = await taskRead<{ dataset_id: string }>(`/dataset-snapshots/${baseline.snapshot_id}`);
    const write = stepWriter(form);
    const experiment = await write<{ id: string }>(`/projects/${resolved.project_id}/experiments`, {
      kind: "task_comparison", name: "Comparação offline", dataset_id: snapshot.dataset_id, snapshot_id: baseline.snapshot_id,
      environment: baseline.environment, variants: [{ name: "baseline", model_version_id: left.model_version_id }, { name: "candidate", model_version_id: right.model_version_id }],
    }, "experiment");
    const run = await write<{ run: { id: string } }>(`/experiments/${experiment.id}/comparisons`, {
      baseline_evaluation_id: baseline.id, candidate_evaluation_ids: [candidate.id],
    }, "comparison");
    experimentId = experiment.id;
    runId = run.run.id;
  } catch (error) {
    return { error: sanitizeApiError(error instanceof Error ? error.message : "Falha ao comparar.") };
  }
  redirect(`${path}/comparison?experiment=${encodeURIComponent(experimentId)}&comparison_run=${encodeURIComponent(runId)}`);
}
