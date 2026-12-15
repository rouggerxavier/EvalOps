import assert from "node:assert/strict";
import test from "node:test";
import { loadTs } from "./helpers/load-ts.mjs";

const { executionStatus, spend, uncertaintyNotes } = loadTs("lib/execution-status.ts");
const now = Date.parse("2026-12-15T12:00:00Z");
const held = { state: "reserved", slots_active: true, reserved_limit_usd: "0.01000000", known_spent_usd: null, held_usd: "0.01000000" };
const execution = (status, budget = held, lease = null) => ({ status, control: { plan_id: "p", cancel_requested_at: null, budget, lease } });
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
});

test("spend never turns an unreported cost into a declared one", () => {
  const imported = (cost) => ({ status: "succeeded", attempts: [{ result: { cost } }] });
  assert.equal(spend(imported({ state: "provided", amount_usd: "0.10" })), "0.10 (declarado)");
  assert.equal(spend(imported({ state: "unknown", amount_usd: null })), "Desconhecido");
  assert.equal(spend(imported({ state: "not_measured", amount_usd: null })), "Não medido");
  assert.equal(spend(execution("queued")), "Ainda não conhecido");
  assert.equal(spend(execution("uncertain", { ...held, state: "unknown" })), "Desconhecido");
});

test("imported captures have no reservation to explain and success is not painted as quality approval", () => {
  assert.equal(uncertaintyNotes({ status: "uncertain" }, now), null);
  assert.equal(executionStatus({ status: "succeeded" }, now).tone, "neutral");
});
