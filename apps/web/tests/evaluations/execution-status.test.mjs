import assert from "node:assert/strict";
import test from "node:test";
import { loadTs } from "../helpers/load-ts.mjs";

const { executionStatus, ledgerSpend, reconciliationState, spend, uncertaintyNotes, USD_PATTERN } = loadTs("lib/execution-status.ts");
const now = Date.parse("2026-12-15T12:00:00Z");
const held = { state: "reserved", slots_active: true, reserved_limit_usd: "0.01000000", known_spent_usd: null, held_usd: "0.01000000" };
const execution = (status, budget = held, lease = null) => ({ status, attempts: [], control: { plan_id: "p", cancel_requested_at: null, budget, lease } });
const lease = (expires_at, state = "active") => ({ state, expires_at });

test("a lapsed lease is never shown as running", () => {
  const lapsed = execution("running", held, lease("2026-12-15T11:59:59Z"));
  assert.deepEqual(executionStatus(lapsed, now), { label: "Sem sinal do runner", tone: "review" });
  assert.match(uncertaintyNotes(lapsed, now).join(" "), /USD 0\.01000000 continua retida e nenhuma chamada é repetida/);
  const alive = execution("running", held, lease("2026-12-15T12:00:30Z"));
  assert.equal(executionStatus(alive, now).label, "Em execução");
  assert.equal(uncertaintyNotes(alive, now), null);
});

test("uncertain spend is unknown, keeps the hold and states the slot", () => {
  const stuck = uncertaintyNotes(execution("uncertain", { ...held, state: "unknown" }), now).join(" ");
  assert.match(stuck, /desconhecido, não zero/);
  assert.match(stuck, /slot de paralelismo também continua retido/);
  assert.match(uncertaintyNotes(execution("cancelled", { ...held, state: "unknown", slots_active: false }), now).join(" "), /slot de paralelismo foi liberado/);
});

test("uncertain outcome with reported cost does not claim a retained hold", () => {
  const settled = { ...held, state: "settled", slots_active: false, known_spent_usd: "0.00150000", held_usd: "0.00000000" };
  const notes = uncertaintyNotes(execution("uncertain", settled), now);
  assert.match(notes.join(" "), /0\.00150000 foi registrado e a reserva foi liberada/);
  assert.equal(uncertaintyNotes(execution("succeeded", settled), now), null);
  const simulated = { ...execution("uncertain", settled), attempts: [{ result: { cost: { state: "provided", amount_usd: "0.00150000", measurement_source: "fixture_declared" } } }] };
  assert.match(uncertaintyNotes(simulated, now).join(" "), /USD 0\.00150000 \(simulado\) foi registrado/);
});

test("spend never turns an unreported cost into a declared one", () => {
  const imported = (cost) => ({ status: "succeeded", attempts: [{ result: { cost } }] });
  assert.equal(spend(imported({ state: "provided", amount_usd: "0.10" })), "0.10 (declarado)");
  assert.equal(spend(imported({ state: "unknown", amount_usd: null })), "Desconhecido");
  assert.equal(spend(imported({ state: "not_measured", amount_usd: null })), "Não medido");
  assert.equal(spend(execution("queued")), "Ainda não conhecido");
  assert.equal(spend(execution("uncertain", { ...held, state: "unknown" })), "Desconhecido");
});

test("fixture spend is labelled as simulated and never looks like a charge", () => {
  const settled = { ...held, state: "settled", slots_active: false, known_spent_usd: "0.00537500", held_usd: "0.00000000" };
  const reported = (measurement_source) => ({ ...execution("succeeded", settled), attempts: [{ result: { cost: { state: "provided", amount_usd: "0.00537500", measurement_source } } }] });
  assert.equal(spend(reported("fixture_declared")), "0.00537500 (simulado)");
  assert.equal(spend(reported("provider_usage")), "0.00537500 (declarado)");
  assert.equal(ledgerSpend(settled, "fixture_declared"), "0.00537500 (simulado)");
  assert.equal(ledgerSpend({ ...settled, known_spent_usd: "0.00000000" }, "server_cancelled_before_lease"), "0.00000000");
  assert.equal(spend(execution("cancelled", { ...settled, known_spent_usd: "0.00000000" })), "0.00000000");
  assert.equal(spend({ status: "succeeded", attempts: [{ result: { cost: { state: "provided", amount_usd: "0.10", measurement_source: "fixture_declared" } } }] }), "0.10 (simulado)");
});

test("reconciliation opens only for an uncertain open charge whose lease deadline has passed", () => {
  const open = { ...held, state: "unknown" };
  const past = "2026-12-15T11:59:59Z", future = "2026-12-15T12:00:30Z";
  const state = (...args) => reconciliationState(execution(...args), now);
  assert.equal(state("uncertain", open, lease(past, "expired")), "open");
  assert.equal(state("running", held, lease(past)), "open");
  assert.equal(state("uncertain", open, lease(future, "completed")), "open");
  assert.equal(state("uncertain", open, lease(future, "lost")), "wait");
  assert.equal(state("running", held, lease(future)), null);
  assert.equal(state("queued"), null);
  assert.equal(state("succeeded", open, lease(past, "completed")), null);
  assert.equal(state("uncertain", { ...held, state: "settled" }, lease(past, "expired")), null);
  assert.equal(reconciliationState({ status: "uncertain" }, now), null);
});

test("an amount that could be a thousands separator is refused, because the record cannot be changed", () => {
  const accepts = (typed) => new RegExp(`^(?:${USD_PATTERN})$`, "v").test(typed);  // how browsers compile the attribute
  for (const typed of ["0", "0,00", "0.125", "0,125", "1,25", "1.5", "1250", "1,2500", "12.34567891", "1000000000"]) assert.ok(accepts(typed), typed);
  for (const typed of ["1.250", "1,250", "12.500", "1.250,00", "1,250.00", "1.123456789", "", "-1", "1e3", ",5", "1,"]) assert.ok(!accepts(typed), typed);
});

test("a reconciled cost is the owner's word, even when the runner had named a fixture price", () => {
  const settled = { ...held, state: "settled", slots_active: false, known_spent_usd: "0.25000000", held_usd: "0.00000000" };
  for (const measurement_source of [null, "fixture_declared"]) {
    const reconciled = { ...execution("uncertain", settled), attempts: [{ result: { cost: { state: "unknown", amount_usd: null, measurement_source } } }] };
    assert.equal(spend(reconciled), "0.25000000 (declarado)");
    assert.match(uncertaintyNotes(reconciled, now).join(" "), /USD 0\.25000000 \(declarado\) foi registrado e a reserva foi liberada/);
  }
  const open = uncertaintyNotes(execution("uncertain", { ...held, state: "unknown" }), now).join(" ");
  assert.match(open, /Um owner pode encerrar a pendência/);
  assert.doesNotMatch(uncertaintyNotes(execution("succeeded", { ...held, state: "unknown" }), now).join(" "), /owner/);
});

test("imported captures have no reservation to explain and success is not painted as quality approval", () => {
  assert.equal(uncertaintyNotes({ status: "uncertain" }, now), null);
  assert.equal(executionStatus({ status: "succeeded" }, now).tone, "neutral");
});
