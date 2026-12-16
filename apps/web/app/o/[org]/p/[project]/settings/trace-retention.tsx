"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";
import { Card } from "@/components/ui/Card";
import { previewTraceRetentionAction, saveTraceRetentionAction, type RetentionState } from "@/lib/actions/retention-actions";
import styles from "./membership-management.module.css";

type Props = { org: string; project: string; projectId: string; currentDays: number | null };

const count = (value: number, one: string, many: string) => `${value.toLocaleString("pt-BR")} ${value === 1 ? one : many}`;
const days = (value: number) => count(value, "dia", "dias");
const utc = (iso: string) => `${new Date(iso).toLocaleString("pt-BR", { timeZone: "UTC", dateStyle: "short", timeStyle: "short" })} UTC`;

export function TraceRetention({ org, project, projectId, currentDays }: Props) {
  const router = useRouter();
  const [state, setState] = useState<RetentionState>({});
  const [pending, setPending] = useState(false);
  const busy = useRef(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const preview = state.preview;
  const open = Boolean(preview);
  // Same rule as the API: turning on or shortening the period deletes more.
  const deletesMore = preview !== undefined && (preview.current_days === null || preview.proposed_days < preview.current_days);

  useEffect(() => {
    if (!open) return;
    const opener = trigger.current;
    dialog.current?.showModal();
    return () => opener?.focus();
  }, [open]);

  async function run(action: (form: FormData) => Promise<RetentionState>, form: FormData) {
    if (busy.current) return;
    busy.current = true; setPending(true); setState(({ preview }) => ({ preview }));
    form.set("org", org); form.set("project", project); form.set("project_id", projectId);
    try {
      const result = await action(form);
      // A failed confirmation keeps the dialog, with fresher numbers when the action returned them.
      setState((previous) => result.error ? { preview: previous.preview, ...result } : result);
      if (result.saved || (result.error && action === saveTraceRetentionAction)) router.refresh();
    } catch { setState({ error: "Não foi possível confirmar o resultado. Atualize a página e confira o prazo atual." }); }
    finally { busy.current = false; setPending(false); }
  }

  function showImpact(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void run(previewTraceRetentionAction, new FormData(event.currentTarget));
  }

  function save(value: number | null, expected: number | null, confirmed = false) {
    const form = new FormData();
    form.set("days", value === null ? "" : String(value));
    form.set("expected_current_days", expected === null ? "" : String(expected));
    if (confirmed) form.set("confirmed", "yes");
    void run(saveTraceRetentionAction, form);
  }

  const error = state.error ? <p role="alert" className="ops-note">{state.error}</p> : null;
  return (
    <div id="trace-retention">
      <Card title="Retenção de traces" subtitle="Apague de vez os traces antigos deste projeto.">
        <p><strong>{currentDays === null ? "Desativada" : `Ativa: ${days(currentDays)}`}</strong></p>
        <p className="ops-note">{currentDays === null
          ? "Os traces ficam guardados sem prazo."
          : `A limpeza diária apaga traces recebidos há ${days(currentDays)} ou mais.`}</p>
        <form onSubmit={showImpact} className="ops-form" aria-busy={pending}>
          <label className="ops-form__field">
            <span>Apagar traces após (dias)</span>
            <input key={currentDays ?? "off"} name="days" type="number" inputMode="numeric" min={1} max={36500} step={1} required defaultValue={currentDays ?? ""} disabled={pending} />
          </label>
          <div className={styles.actions}>
            <button ref={trigger} type="submit" className="btn btn--primary" disabled={pending}>{pending && !open ? "Aguarde…" : "Ver impacto"}</button>
            {currentDays !== null ? <button type="button" className="btn" disabled={pending} onClick={() => save(null, currentDays)}>Desativar retenção</button> : null}
          </div>
        </form>
        {!open ? error : null}
        {state.saved ? <p role="status" className="ops-note">{state.saved.current_days === null
          ? "Retenção desativada. Nenhum outro trace será apagado."
          : `Retenção de ${days(state.saved.current_days)} salva. Os traces vencidos saem na próxima limpeza diária.`}</p> : null}
      </Card>
      {preview ? <dialog ref={dialog} className={styles.dialog} aria-labelledby="trace-retention-title" aria-describedby="trace-retention-impact"
        onCancel={(event) => { event.preventDefault(); if (!pending) setState({}); }}
        // Browsers may close on a repeated Escape even when cancel is prevented; a save result may already be in the state.
        onClose={() => setState(({ preview: _closed, ...rest }) => rest)}>
        <h2 id="trace-retention-title">{deletesMore
          ? `Apagar traces após ${days(preview.proposed_days)}?`
          : `Guardar traces por ${days(preview.proposed_days)}?`}</h2>
        <div id="trace-retention-impact">
          <p>Hoje a retenção está {preview.current_days === null ? "desativada" : `em ${days(preview.current_days)}`}. Com o novo prazo, até <strong>{count(preview.eligible_traces, "trace", "traces")}</strong> {preview.eligible_traces === 1 ? "recebido" : "recebidos"} até {utc(preview.cutoff)} {preview.eligible_traces === 1 ? "sai" : "saem"} na próxima limpeza diária, inclusive os ocultos.</p>
          {deletesMore ? <p><strong>Não há como desfazer.</strong> A limpeza apaga o trace com seus spans, avaliações e feedback.</p> : null}
          <p>Continuam guardados: cópias em datasets, resultados de experimentos, auditoria, exports e backups. Traces com replay pendente ou citados como evidência em casos, investigações ou execuções não são apagados. O custo das avaliações continua no orçamento do juiz.</p>
          <p className="ops-note">Contagem de {utc(preview.as_of)}. Ela muda conforme chegam e vencem traces.</p>
        </div>
        {error}
        <div className={styles.actions}>
          <button type="button" className="btn" autoFocus disabled={pending} onClick={() => setState({})}>Cancelar</button>
          <button type="button" className={deletesMore ? "btn btn--danger" : "btn btn--primary"} disabled={pending}
            onClick={() => save(preview.proposed_days, preview.current_days, deletesMore)}>{pending ? "Aguarde…" : deletesMore ? "Apagar traces antigos" : "Salvar prazo"}</button>
        </div>
      </dialog> : null}
    </div>
  );
}
