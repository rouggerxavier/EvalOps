"use client";

import { useState } from "react";
import { useFormStatus } from "react-dom";

import { deleteApiKeyAction, revokeApiKeyAction } from "@/lib/actions";
import { GENERIC_ERROR } from "@/lib/safe-error";
import { emitToast } from "@/lib/toast";

type Props = {
  org: string;
  project: string;
  projectId: string;
  keyId: string;
  revoked: boolean;
};

function ConfirmButton() {
  const { pending } = useFormStatus();
  return <button type="submit" className="btn btn--danger btn--sm" disabled={pending}>Confirmar</button>;
}

export function ApiKeyActions({ org, project, projectId, keyId, revoked }: Props) {
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string>();
  const action = revoked ? deleteApiKeyAction : revokeApiKeyAction;

  async function confirm(form: FormData) {
    const result = await action(form).catch(() => ({ error: GENERIC_ERROR }));
    setError(result.error);
    if (result.error) return;
    setConfirming(false);
    emitToast({ tone: "ok", title: "Chaves de API", message: revoked ? "Chave excluída." : "Chave revogada." });
  }

  if (!confirming) {
    return (
      <button type="button" className="btn btn--sm" onClick={() => setConfirming(true)}>
        {revoked ? "Excluir" : "Revogar"}
      </button>
    );
  }

  return (
    <div className="ops-confirm" role="group" aria-label={revoked ? "Confirmar exclusão" : "Confirmar revogação"}>
      <span>{revoked ? "Excluir chave?" : "Revogar chave?"}</span>
      <form action={confirm}>
        <input type="hidden" name="org" value={org} />
        <input type="hidden" name="project" value={project} />
        <input type="hidden" name="project_id" value={projectId} />
        <input type="hidden" name="key_id" value={keyId} />
        <ConfirmButton />
      </form>
      <button type="button" className="btn btn--sm" onClick={() => { setConfirming(false); setError(undefined); }}>Cancelar</button>
      {error ? <p role="alert" className="ops-flash ops-flash--error">{error}</p> : null}
    </div>
  );
}
