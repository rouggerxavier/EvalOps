"use server";

import { revalidatePath } from "next/cache";
import { membershipRequest } from "../api";
import type { TraceRetention, TraceRetentionPreview } from "../types/index";

export type RetentionState = { error?: string; preview?: TraceRetentionPreview; saved?: TraceRetention };

const MAX_DAYS = 36500;

function failure(error: unknown): RetentionState {
  const message = error instanceof Error ? error.message : "";
  if (message.startsWith("API 401")) return { error: "Entre com sua conta pessoal para continuar. Sua sessão pode ter expirado." };
  if (message.startsWith("API 403")) return { error: "Somente um owner pode alterar a retenção. Atualize a página." };
  if (message.startsWith("API 404")) return { error: "Projeto indisponível. Atualize a página." };
  if (message.includes("retention_changed")) return { error: "O prazo mudou enquanto você confirmava. Confira o impacto de novo." };
  if (message.startsWith("API 409")) return { error: "A organização está sendo alterada agora. Tente novamente em instantes." };
  if (message.startsWith("API 422")) return { error: `Informe um número inteiro de dias, de 1 a ${MAX_DAYS}.` };
  return { error: "Não foi possível confirmar o resultado. Atualize a página e confira o prazo atual." };
}

/** Empty is "off"; anything that is not a whole number of days in range is undefined. */
function parseDays(value: FormDataEntryValue | null): number | null | undefined {
  const raw = String(value ?? "");
  if (raw === "") return null;
  const days = /^[1-9]\d{0,4}$/.test(raw) ? Number(raw) : undefined;
  return days !== undefined && days <= MAX_DAYS ? days : undefined;
}

function endpoint(form: FormData): string | null {
  const id = String(form.get("project_id") ?? "");
  return /^[a-zA-Z0-9_-]{1,64}$/.test(id) ? `/projects/${id}/trace-retention` : null;
}

export async function previewTraceRetentionAction(form: FormData): Promise<RetentionState> {
  const url = endpoint(form);
  const days = parseDays(form.get("days"));
  if (!url) return failure(new Error("API 404"));
  if (!days) return failure(new Error("API 422"));
  try { return { preview: await membershipRequest<TraceRetentionPreview>(`${url}/preview`, "POST", { days }) }; }
  catch (error) { return failure(error); }
}

export async function saveTraceRetentionAction(form: FormData): Promise<RetentionState> {
  const url = endpoint(form);
  const days = parseDays(form.get("days"));
  const expected = parseDays(form.get("expected_current_days"));
  const [org, project] = [String(form.get("org") ?? ""), String(form.get("project") ?? "")];
  if (!url || ![org, project].every((value) => /^[a-zA-Z0-9_-]{1,255}$/.test(value))) return failure(new Error("API 404"));
  if (days === undefined || expected === undefined) return failure(new Error("API 422"));
  try {
    const saved = await membershipRequest<TraceRetention>(url, "PUT", {
      days, expected_current_days: expected, confirm_historical_deletion: form.get("confirmed") === "yes",
    });
    revalidatePath(`/o/${org}/p/${project}/settings`);
    return { saved };
  } catch (error) {
    const result = failure(error);
    // Someone else changed the period: what was confirmed is stale, so show the impact again.
    if (days !== null && error instanceof Error && error.message.includes("retention_changed")) {
      return { ...result, preview: (await previewTraceRetentionAction(form)).preview };
    }
    return result;
  }
}
