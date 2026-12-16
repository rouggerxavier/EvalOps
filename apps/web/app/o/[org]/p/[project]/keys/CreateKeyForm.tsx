"use client";

import { useActionState } from "react";

import { CopyTextButton } from "@/components/ui/CopyTextButton";
import { createApiKeyAction } from "@/lib/actions";
import { keepOnError } from "@/lib/keep-on-error";
import { GENERIC_ERROR } from "@/lib/safe-error";

type State = Awaited<ReturnType<typeof createApiKeyAction>>;

/** The secret comes back in the action's answer and lives only here: never in a URL, a cookie, or the page's HTML. */
export function CreateKeyForm({ org, project, projectId }: { org: string; project: string; projectId: string }) {
  const [state, action, pending] = useActionState(async (previous: State, form: FormData): Promise<State> => {
    const next = await createApiKeyAction(form).catch((): State => ({ error: GENERIC_ERROR }));
    // A failed second key must not take away the first secret, which may not have been copied yet.
    return next.error ? { key: previous.key, error: next.error } : next;
  }, {});
  return (
    <>
      {state.key ? (
        <section className="card ops-key-flash" role="status">
          <div>
            <h2 className="card__title">Chave criada. Copie agora.</h2>
            <p className="card__subtitle">Este segredo não será mostrado de novo.</p>
          </div>
          <code className="mono">{state.key}</code>
          <div className="row">
            <CopyTextButton text={state.key} label="Copiar" copiedLabel="Copiado" />
            <span className="t__muted">Guarde esta chave em local seguro.</span>
          </div>
        </section>
      ) : null}

      <section className="card">
        <div className="card__header"><h2 className="card__title">Criar chave</h2></div>
        <form action={action} onReset={keepOnError(state)} className="ops-form ops-form__grid">
          <input type="hidden" name="org" value={org} />
          <input type="hidden" name="project" value={project} />
          <input type="hidden" name="project_id" value={projectId} />
          <label className="ops-form__field">
            <span>Nome</span>
            <input name="name" placeholder="production-ingest" minLength={2} required />
          </label>
          <label className="ops-form__field">
            <span>Ambiente</span>
            <select name="environment" defaultValue="prod">
              <option value="prod">Produção</option>
              <option value="staging">Staging</option>
              <option value="dev">Dev</option>
            </select>
          </label>
          <details className="ops-inline">
            <summary>Permissões avançadas</summary>
            <fieldset className="ops-form">
              <legend>Escopos</legend>
              <label><input type="checkbox" name="scopes" value="ingest" defaultChecked /> ingest</label>
              <label><input type="checkbox" name="scopes" value="read" defaultChecked /> read</label>
              <label><input type="checkbox" name="scopes" value="evaluate" /> evaluate</label>
            </fieldset>
          </details>
          <button type="submit" className="btn btn--primary" disabled={pending}>Criar chave</button>
          {state.error ? <p role="alert" className="ops-flash ops-flash--error">{state.error}</p> : null}
        </form>
      </section>
    </>
  );
}
