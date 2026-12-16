"use server";

import { membershipRequest } from "../api";
import type { DeletionJob, DeletionPreview } from "../types/index";

export type DeletionState = { error?: string; preview?: DeletionPreview; job?: DeletionJob };

function failure(error: unknown): DeletionState {
  const message = error instanceof Error ? error.message : "";
  if (message.startsWith("API 401")) return { error: "Entre com sua conta pessoal para continuar. Sua sessão pode ter expirado." };
  if (message.startsWith("API 403")) return { error: "Somente um owner pode excluir. Atualize a página." };
  if (message.startsWith("API 404")) return { error: "Não encontrado. Atualize a página." };
  if (message.startsWith("API 409")) return { error: "Nada foi excluído: ainda há trabalho em andamento. Confira as pendências e tente de novo em instantes." };
  if (message.startsWith("API 422")) return { error: "O identificador digitado não confere. Nada foi excluído." };
  return { error: "Não foi possível confirmar o resultado. Atualize a página antes de tentar de novo." };
}

function endpoint(form: FormData): string | null {
  const id = String(form.get("target_id") ?? "");
  const scope = form.get("scope");
  return (scope === "project" || scope === "organization") && /^[a-zA-Z0-9_-]{1,64}$/.test(id) ? `/${scope}s/${id}` : null;
}

export async function previewDeletionAction(form: FormData): Promise<DeletionState> {
  const url = endpoint(form);
  if (!url) return failure(new Error("API 404"));
  try { return { preview: await membershipRequest<DeletionPreview>(`${url}/deletion-preview`) }; }
  catch (error) { return failure(error); }
}

export async function requestDeletionAction(form: FormData): Promise<DeletionState> {
  const url = endpoint(form);
  if (!url) return failure(new Error("API 404"));
  try {
    return { job: await membershipRequest<DeletionJob>(`${url}/deletion`, "POST", { confirm_slug: String(form.get("confirm_slug") ?? "") }) };
  } catch (error) {
    const result = failure(error);
    // Something started after the dialog opened: show what is pending now.
    if (error instanceof Error && error.message.startsWith("API 409")) return { ...result, preview: (await previewDeletionAction(form)).preview };
    return result;
  }
}
