"use client";
import { useActionState, useEffect, useState } from "react";
import { useFormStatus } from "react-dom";
import { USD_PATTERN } from "@/lib/execution-status";
import { planOperation } from "./actions";
function Submit({ ready, label }: { ready: boolean; label: string }) {
  const { pending } = useFormStatus();
  return <button className="btn btn--primary" disabled={!ready || pending}>{pending ? "Salvando…" : label}</button>;
}
export function PlanForm({ org, project, intent = "plan", id }: { org: string; project: string; intent?: "plan" | "enqueue" | "cancel" | "reconcile"; id?: string }) {
  const [state, action] = useActionState(planOperation, {});
  const [operation, setOperation] = useState("");
  const [payload, setPayload] = useState("");
  const [error, setError] = useState("");
  const [amount, setAmount] = useState("");
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  useEffect(() => setOperation(crypto.randomUUID()), []);
  async function upload(file?: File) {
    if (!file) return;
    if (file.size > 10 * 1024 * 1024) { setError("Arquivo excede 10 MiB."); return; }
    setPayload(await file.text()); setError("");
  }
  const label = intent === "plan" ? "Selar plano" : intent === "enqueue" ? "Reservar e enfileirar" : intent === "reconcile" ? "Registrar custo e encerrar" : "Solicitar cancelamento";
  return <form action={action} className="ops-form"><input type="hidden" name="org" value={org} /><input type="hidden" name="project" value={project} /><input type="hidden" name="intent" value={intent} /><input type="hidden" name="id" value={id ?? ""} /><input type="hidden" name="operation" value={operation} />
    {intent === "plan" && <><label className="ops-form__field">Arquivo de plano JSON<input type="file" disabled={!operation} accept="application/json,.json" onChange={event => void upload(event.target.files?.[0])} /></label><label className="ops-form__field">Runner e manifest JSON<textarea name="payload" disabled={!operation} rows={10} required value={payload} onChange={event => { setPayload(event.target.value); setError(""); }} /></label><p>Formato: objeto com runner_id e manifest. Selar não reserva orçamento nem executa código.</p></>}
    {intent === "enqueue" && <p>Esta ação reserva o teto declarado na organização e no projeto. Antes do lease, cancelar libera a reserva sem iniciar código.</p>}
    {intent === "reconcile" && <><label className="ops-form__field">Custo real em USD<input name="amount" inputMode="decimal" autoComplete="off" required aria-describedby="amount-hint" pattern={USD_PATTERN} title="Não use separador de milhar. Com três casas decimais, acrescente um zero: 1,2340." value={amount} onChange={event => { setAmount(event.target.value); setConfirmed(false); }} /></label><p id="amount-hint">Vírgula ou ponto só para os decimais, sem separador de milhar. Use 0 se nada foi cobrado.</p><label className="ops-form__field">Motivo<textarea name="reason" rows={3} required maxLength={2000} value={reason} onChange={event => setReason(event.target.value)} /></label><label className="checkbox-row"><input type="checkbox" required checked={confirmed} onChange={event => setConfirmed(event.target.checked)} /><span>Confirmo USD {amount.replace(",", ".") || "—"} como custo real. O registro não pode ser alterado.</span></label></>}
    {state.error && <p role="alert">{state.error}</p>}{error && <p role="alert">{error}</p>}<Submit ready={!!operation && !error && (intent !== "plan" || !!payload)} label={label} /></form>;
}
