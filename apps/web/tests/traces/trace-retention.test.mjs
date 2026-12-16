import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { loadTs } from "../helpers/load-ts.mjs";

const base = { org: "team", project: "app", project_id: "prj_1" };
const preview = { current_days: null, proposed_days: 30, as_of: "2026-03-10T12:00:00Z", cutoff: "2026-02-08T12:00:00Z", eligible_traces: 2, excluded_scopes: [] };
function form(values) { const f = new FormData(); for (const [k, v] of Object.entries({ ...base, ...values })) f.set(k, v); return f; }
function harness(respond = () => ({})) {
  const calls = [], refreshed = [];
  return { calls, refreshed, ...loadTs("lib/actions/retention-actions.ts", {
    "next/cache": { revalidatePath: (path) => refreshed.push(path) },
    "@/lib/api": { membershipRequest: async (...args) => { calls.push(args); return respond(...args); } },
  }) };
}

test("preview accepts only whole days in range and never saves", async () => {
  const h = harness(() => preview);
  assert.deepEqual(await h.previewTraceRetentionAction(form({ days: "30" })), { preview });
  assert.deepEqual(h.calls, [["/projects/prj_1/trace-retention/preview", "POST", { days: 30 }]]);
  assert.deepEqual(h.refreshed, []);
  for (const days of ["", "0", "-1", "1.5", "030", "1e3", "36501", "abc"]) {
    const invalid = harness();
    assert.match((await invalid.previewTraceRetentionAction(form({ days }))).error, /de 1 a 36500/);
    assert.deepEqual(invalid.calls, []);
  }
  const crafted = harness();
  assert.ok((await crafted.previewTraceRetentionAction(form({ project_id: "../organizations/x", days: "30" }))).error);
  assert.deepEqual(crafted.calls, []);
});

test("saving sends the confirmed value, the expected period and an explicit confirmation", async () => {
  const saved = { current_days: 30, as_of: preview.as_of, cutoff: preview.cutoff };
  const h = harness(() => saved);
  assert.deepEqual(await h.saveTraceRetentionAction(form({ days: "30", expected_current_days: "", confirmed: "yes" })), { saved });
  assert.deepEqual(h.calls, [["/projects/prj_1/trace-retention", "PUT", { days: 30, expected_current_days: null, confirm_historical_deletion: true }]]);
  assert.deepEqual(h.refreshed, ["/o/team/p/app/settings"]);
  const off = harness(() => ({ ...saved, current_days: null }));
  await off.saveTraceRetentionAction(form({ days: "", expected_current_days: "30" }));
  assert.deepEqual(off.calls[0][2], { days: null, expected_current_days: 30, confirm_historical_deletion: false });
});

test("a concurrent change keeps the period and returns the new impact to confirm again", async () => {
  const fresh = { ...preview, current_days: 90 };
  const h = harness((path) => { if (path.endsWith("/preview")) return fresh; throw new Error("API 409: retention_changed"); });
  const result = await h.saveTraceRetentionAction(form({ days: "30", expected_current_days: "", confirmed: "yes" }));
  assert.match(result.error, /Confira o impacto de novo/);
  assert.deepEqual(result.preview, fresh);
  assert.equal(h.calls.filter(([, method]) => method === "PUT").length, 1, "never retried without the user");
  assert.deepEqual(h.refreshed, []);
});

test("errors are fixed and never echo the backend", async () => {
  for (const [error, pattern] of [["API 401: secret", /conta pessoal/], ["API 403: secret", /owner/], ["API 404: secret", /indisponível/],
    ["API 409: membership_conflict", /Tente novamente/], ["API 422: secret", /36500/], ["API 503: secret", /confira o prazo atual/], ["boom secret", /confira o prazo atual/]]) {
    const h = harness(() => { throw new Error(error); });
    const result = await h.saveTraceRetentionAction(form({ days: "30", expected_current_days: "" }));
    assert.match(result.error, pattern); assert.doesNotMatch(result.error, /secret|membership_conflict/);
    assert.deepEqual(h.refreshed, []);
  }
});

test("transport lets only the known conflict code through", async (t) => {
  let detail = "retention_changed";
  t.mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({ detail }), { status: 409 }));
  const api = loadTs("lib/api.ts", { react: { cache: (fn) => fn }, "@/lib/auth": { getSession: async () => ({ token: "personal" }) }, "@/lib/config": { getApiBaseUrl: () => "http://localhost/v1" } });
  await assert.rejects(api.membershipRequest("/x", "PUT", {}), /^Error: API 409: retention_changed$/);
  detail = "internal detail";
  await assert.rejects(api.membershipRequest("/x", "PUT", {}), /^Error: API 409: $/);
});

test("the card starts disabled, suggests no period and offers to turn off only when active", () => {
  const { TraceRetention } = loadTs("app/o/[org]/p/[project]/settings/trace-retention.tsx", {
    "next/navigation": { useRouter: () => ({ refresh() {} }) }, "@/lib/actions/retention-actions": {}, "./membership-management.module.css": {},
  });
  const html = (currentDays) => renderToStaticMarkup(React.createElement(TraceRetention, { org: "team", project: "app", projectId: "prj_1", currentDays }));
  const off = html(null);
  assert.match(off, /<strong>Desativada<\/strong>/);
  assert.match(off.match(/<input[^>]*name="days"[^>]*>/)[0], /value=""/);
  assert.doesNotMatch(off, /Desativar retenção|<dialog|placeholder/);
  assert.match(off, /Ver impacto/);
  const on = html(30);
  assert.match(on, /Ativa: 30 dias/); assert.match(on, /Desativar retenção/); assert.match(on, /value="30"/);
  assert.match(html(1), /Ativa: 1 dia</);
});
