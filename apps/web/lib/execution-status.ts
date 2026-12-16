import type { BudgetSummary, ImportedExecution } from "./execution-types";

const labels: Record<string, string> = { queued: "Na fila", running: "Em execução", cancelled: "Cancelada", succeeded: "Concluída", failed: "Falhou", uncertain: "Incerta", timed_out: "Tempo esgotado" };

/** The API notices a lapsed lease only on the next runner or cancel request, so the screen must not keep saying "running". */
export function leaseLapsed(execution: ImportedExecution, now = Date.now()) {
  const lease = execution.control?.lease;
  return execution.status === "running" && lease?.state === "active" && Date.parse(lease.expires_at) <= now;
}

export function executionStatus(execution: ImportedExecution, now = Date.now()) {
  if (leaseLapsed(execution, now)) return { label: "Sem sinal do runner", tone: "review" };
  const tone = execution.status === "uncertain" ? "review" : ["failed", "timed_out"].includes(execution.status) ? "failed" : "neutral";
  return { label: labels[execution.status] ?? execution.status, tone };
}

export const unreportedCosts = { unknown: "Desconhecido", not_measured: "Não medido" };

/** A fixture's price is part of the test data: nothing was charged. Any other amount is the producer's word. */
function reported(amount: string | null, source?: string | null) {
  return `${amount} (${source === "fixture_declared" ? "simulado" : "declarado"})`;
}

/** Without a runner report there is nothing declared: the API itself settles work that never started as zero. */
export function ledgerSpend(budget: BudgetSummary, source?: string | null) {
  if (budget.known_spent_usd) return source && source !== "server_cancelled_before_lease" ? reported(budget.known_spent_usd, source) : budget.known_spent_usd;
  return budget.state === "unknown" ? unreportedCosts.unknown : "Ainda não conhecido";
}

/** Reserved runs read the ledger; imported captures only repeat what the producer declared. */
export function spend(execution: ImportedExecution) {
  const budget = execution.control?.budget;
  const cost = execution.attempts.at(-1)?.result.cost;
  if (budget) return ledgerSpend(budget, cost?.measurement_source);
  if (!cost) return "Sem dados";
  return cost.state === "provided" ? reported(cost.amount_usd, cost.measurement_source) : unreportedCosts[cost.state];
}

/** Why the outcome is open and what stays blocked; null when there is nothing uncertain to explain. */
export function uncertaintyNotes(execution: ImportedExecution, now = Date.now()): string[] | null {
  const budget = execution.control?.budget;
  if (!budget) return null;
  if (leaseLapsed(execution, now)) return [
    "O runner parou de renovar o lease. A execução passa a incerta no próximo contato de um runner ou ao solicitar o cancelamento.",
    `A reserva de USD ${budget.held_usd} continua retida e nenhuma chamada é repetida.`,
  ];
  if (budget.state === "unknown") return [
    ...(execution.status === "uncertain" ? ["O desfecho não foi confirmado: o trabalho pode ter começado e gerado cobrança."] : []),
    `O gasto é desconhecido, não zero. A reserva de USD ${budget.held_usd} continua retida.`,
    budget.slots_active ? "O slot de paralelismo também continua retido, porque o fim do isolamento não foi confirmado." : "O slot de paralelismo foi liberado pelo relatório do runner.",
    "Nenhuma tentativa é repetida automaticamente. Repetir exige novo plano, nova admissão e orçamento disponível. Ainda não há conciliação pela interface.",
  ];
  if (execution.status === "uncertain") return [`O desfecho não foi confirmado, mas o gasto informado de USD ${budget.known_spent_usd} foi registrado e a reserva foi liberada.`];
  return null;
}
