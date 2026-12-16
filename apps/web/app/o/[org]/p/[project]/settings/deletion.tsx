"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";
import { Card } from "@/components/ui/Card";
import { previewDeletionAction, requestDeletionAction, type DeletionState } from "@/lib/actions/deletion-actions";
import styles from "./membership-management.module.css";

type Props = { scope: "project" | "organization"; targetId: string; slug: string };

const TEXT = {
  project: { title: "Excluir projeto", target: "o projeto", closed: "O projeto fecha na hora para todos, inclusive para as chaves de API." },
  organization: { title: "Excluir organização", target: "a organização", closed: "A organização e todos os projetos dela fecham na hora para todos, inclusive para as chaves de API." },
};

// [one, many] by table. Only what people recognize; the dialog says the rest of the content goes too.
const LEAVES: Record<string, [string, string]> = {
  projects: ["projeto", "projetos"], traces: ["trace", "traces"], evaluation_runs: ["avaliação", "avaliações"],
  datasets: ["dataset", "datasets"], experiments: ["experimento", "experimentos"], prompts: ["prompt", "prompts"],
  rubrics: ["rubrica", "rubricas"], investigations: ["investigação", "investigações"], export_jobs: ["export", "exports"],
  api_keys: ["chave de API", "chaves de API"], memberships: ["acesso de membro", "acessos de membros"],
  organization_invitations: ["convite", "convites"],
};

const PENDING: Record<string, string> = {
  executions_in_flight: "Execuções na fila ou em andamento",
  execution_leases_active: "Runners trabalhando agora",
  execution_reservations_held: "Reservas de orçamento em aberto",
  executions_uncertain: "Execuções com gasto incerto, à espera de conciliação",
};

const total = (value: number) => value.toLocaleString("pt-BR");

export function Deletion({ scope, targetId, slug }: Props) {
  const router = useRouter();
  const [state, setState] = useState<DeletionState>({});
  const [typed, setTyped] = useState("");
  const [waiting, setWaiting] = useState(false);
  const busy = useRef(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const { preview } = state;
  const open = Boolean(preview);
  const text = TEXT[scope];

  useEffect(() => {
    if (!open) return;
    const opener = trigger.current;
    dialog.current?.showModal();
    return () => opener?.focus();
  }, [open]);

  async function run(action: (form: FormData) => Promise<DeletionState>) {
    if (busy.current) return;
    busy.current = true; setWaiting(true); setState(({ preview }) => ({ preview }));
    const form = new FormData();
    form.set("scope", scope); form.set("target_id", targetId); form.set("confirm_slug", typed);
    let leaving = false;
    try {
      const result = await action(form);
      // The page behind the dialog no longer exists: follow the deletion on its own page.
      if (result.job) { leaving = true; router.push(`/app/deletions/${result.job.deletion_id}`); return; }
      setState((previous) => ({ preview: previous.preview, ...result }));
    } catch { setState({ error: "Não foi possível confirmar o resultado. Atualize a página antes de tentar de novo." }); }
    finally { if (!leaving) { busy.current = false; setWaiting(false); } }
  }

  function close() { setState({}); setTyped(""); }
  function confirm(event: FormEvent) { event.preventDefault(); if (typed === slug) void run(requestDeletionAction); }

  const error = state.error ? <p role="alert" className="ops-note">{state.error}</p> : null;
  const leaves = Object.entries(LEAVES).flatMap(([table, [one, many]]) => {
    const value = (preview?.resource_counts[table] ?? 0);
    return value && !(scope === "project" && table === "projects") ? [`${total(value)} ${value === 1 ? one : many}`] : [];
  });
  const kept = preview?.kept_counts ?? {};
  const blocked = Boolean(preview?.pending.length);
  return (
    <div id={`delete-${scope}`}>
      <Card title={text.title} subtitle="Apaga o conteúdo de vez e guarda o registro financeiro.">
        <button ref={trigger} type="button" className="btn" disabled={waiting} onClick={() => void run(previewDeletionAction)}>{waiting && !open ? "Aguarde…" : "Ver o que será apagado"}</button>
        {!open ? error : null}
      </Card>
      {preview ? <dialog ref={dialog} className={styles.dialog} aria-labelledby={`delete-${scope}-title`} aria-describedby={`delete-${scope}-impact`}
        onCancel={(event) => { event.preventDefault(); if (!waiting) close(); }}
        // Browsers may close on a repeated Escape even when cancel is prevented.
        onClose={close}>
        <h2 id={`delete-${scope}-title`}>Excluir {text.target} {slug}?</h2>
        <div id={`delete-${scope}-impact`}>
          <p><strong>Não há como desfazer.</strong> {text.closed} O conteúdo é apagado em seguida.</p>
          <p><strong>Sai:</strong> {leaves.length ? `${leaves.join(", ")} e todo o restante do conteúdo.` : "todo o conteúdo."}</p>
          <p><strong>Fica:</strong> os totais de uso e de custo, o ledger de execuções e um registro da exclusão com quem pediu, quando e o ID.{kept.executions
            ? ` Também ficam ${total(kept.executions)} ${kept.executions === 1 ? "execução controlada com a evidência dela" : "execuções controladas com a evidência delas"}, inclusive o conteúdo enviado e o motivo das conciliações, porque o banco protege essas linhas.` : ""}</p>
          <p>Contas de usuário não são apagadas. Backups e arquivos já baixados não são alcançados.</p>
        </div>
        {blocked ? <div role="alert">
          <p><strong>Ainda não é possível excluir.</strong> Resolva antes:</p>
          <ul>{preview.pending.map(({ code, count }) => <li key={code}>{PENDING[code] ?? "Outra pendência"}: {total(count)}</li>)}</ul>
        </div> : null}
        {error}
        <form onSubmit={confirm} className="ops-form" aria-busy={waiting}>
          {blocked ? null : <label className="ops-form__field">
            <span>Digite <strong>{slug}</strong> para confirmar</span>
            <input value={typed} onChange={(event) => setTyped(event.target.value)} autoComplete="off" autoCapitalize="none" spellCheck={false} disabled={waiting} />
          </label>}
          <div className={styles.actions}>
            <button type="button" className="btn" disabled={waiting} onClick={close}>Cancelar</button>
            {blocked ? null : <button type="submit" className="btn btn--danger" disabled={waiting || typed !== slug}>{waiting ? "Aguarde…" : `${text.title} de vez`}</button>}
          </div>
        </form>
      </dialog> : null}
    </div>
  );
}
