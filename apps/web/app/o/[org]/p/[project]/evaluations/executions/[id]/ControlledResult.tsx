import Link from "next/link";
import { taskRead } from "@/lib/api";
import type { ExecutionBudget, ImportedExecution, Reconciliation } from "@/lib/types/execution-types";
import { PlanForm } from "../plans/PlanForm";
import { executionStatus, ledgerSpend, reconciliationState, uncertaintyNotes, unreportedCosts } from "@/lib/execution-status";
export async function ControlledResult({ result, org, project, canCancel, isOwner }: { result: ImportedExecution; org: string; project: string; canCancel: boolean; isOwner: boolean }) {
  const budget = await taskRead<ExecutionBudget>(`/executions/${encodeURIComponent(result.id)}/budget`);
  const notes = uncertaintyNotes(result);
  const lease = result.control?.lease;
  const pending = isOwner ? reconciliationState(result) : null;
  const reconciled = isOwner && result.status === "uncertain" && budget.state === "settled"
    ? (await taskRead<{ reconciliation: Reconciliation | null }>(`/executions/${encodeURIComponent(result.id)}/reconciliation`)).reconciliation : null;
  return <div className="page ops-page"><header className="ops-page-header"><div><h1>Execução controlada</h1><p style={{ overflowWrap: "anywhere" }}>{result.id} · {result.environment}</p></div><Link href={`/o/${org}/p/${project}/evaluations/executions`}>Execuções</Link></header>
    <section className="card"><h2>{executionStatus(result).label}</h2>{notes && <div role="note">{notes.map(note => <p key={note}>{note}</p>)}</div>}<p>Estado técnico não aprova qualidade. Reserva não significa gasto.</p>{result.control && <Link href={`/o/${org}/p/${project}/evaluations/executions/plans/${result.control.plan_id}`}>Plano selado</Link>}<p style={{ overflowWrap: "anywhere" }}>Manifest: {result.manifest_hash}</p>{result.control?.cancel_requested_at && <p>Cancelamento solicitado em {result.control.cancel_requested_at}.</p>}{canCancel && ["queued", "running"].includes(result.status) && <PlanForm org={org} project={project} id={result.id} intent="cancel" />}</section>
    <section className="card"><h2>Orçamento em USD</h2><dl><dt>Teto reservado</dt><dd><data value={budget.reserved_limit_usd}>{budget.reserved_limit_usd}</data></dd><dt>Reserva ainda retida</dt><dd><data value={budget.held_usd}>{budget.held_usd}</data></dd><dt>Gasto conhecido</dt><dd>{ledgerSpend(budget, budget.entries.find(entry => entry.kind === "settle")?.measurement_source)}</dd><dt>Slots retidos</dt><dd>{budget.slots_active ? "Sim" : "Não"}</dd></dl><p>Gasto desconhecido mantém reserva e não autoriza repetição automática.</p></section>
    {(pending || reconciled) && <section className="card"><h2>Conciliação</h2>
      {pending === "wait" && <p>O runner ainda pode estar trabalhando. A conciliação abre quando o prazo do lease terminar, em {lease?.expires_at}.</p>}
      {pending === "open" && <><p>Confira no provider quanto esta execução custou. O registro liquida a reserva no mês em que ela foi feita e libera o slot. A execução continua incerta.</p><PlanForm org={org} project={project} id={result.id} intent="reconcile" /></>}
      <div aria-live="polite">{reconciled && <dl><dt>Custo informado em USD</dt><dd>{reconciled.amount_usd} (declarado)</dd><dt>Motivo</dt><dd style={{ overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}>{reconciled.reason}</dd><dt>Registrado por</dt><dd style={{ overflowWrap: "anywhere" }}>{reconciled.created_by}</dd><dt>Registrado em</dt><dd>{reconciled.created_at}</dd></dl>}
      {reconciled && reconciled.warnings.length > 0 && <p>O custo informado passou do teto reservado. O valor real foi mantido e conta no orçamento do mês da reserva.</p>}</div>
    </section>}
    {lease && <section className="card"><h2>Lease do runner</h2><dl><dt>Runner</dt><dd style={{ overflowWrap: "anywhere" }}>{lease.runner_id}</dd><dt>Obtido em</dt><dd>{lease.claimed_at}</dd><dt>Último heartbeat</dt><dd>{lease.heartbeat_at ?? "Nenhum"}</dd><dt>{lease.ended_at ? "Encerrado em" : "Expira em"}</dt><dd>{lease.ended_at ?? lease.expires_at}</dd></dl></section>}
    {result.attempts.map(attempt => <section className="card" key={attempt.id}><h2>Tentativa {attempt.attempt_number}</h2><p style={{ overflowWrap: "anywhere" }}>{attempt.result.exit_reason}</p><p>{attempt.result.cost.state === "provided" ? `USD ${attempt.result.cost.amount_usd} · ${attempt.result.cost.measurement_source}` : `Custo: ${unreportedCosts[attempt.result.cost.state].toLowerCase()}`}</p>{attempt.result.warnings.length > 0 && <ul>{attempt.result.warnings.map(warning => <li key={warning}>{warning}</li>)}</ul>}<p>{attempt.result.terminal_source === "runner_report" ? "O relatório é uma declaração do runner. O EvalOps não verifica o processo nem oferece sandbox gerenciado." : "O EvalOps encerrou esta tentativa sem aceitar um relatório do runner."}</p></section>)}
    <section className="card"><h2>Ledger</h2><div className="table-wrap"><table className="t"><thead><tr><th>Evento</th><th>USD</th><th>Fonte</th><th>Versão</th></tr></thead><tbody>{budget.entries.map(entry => <tr key={entry.id}><td>{entry.kind}</td><td>{entry.amount_usd}</td><td>{entry.measurement_source}</td><td>{entry.pricing_version}</td></tr>)}</tbody></table></div></section>
  </div>;
}
