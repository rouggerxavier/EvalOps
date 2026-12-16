import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { loadTs } from "../helpers/load-ts.mjs";

const preview = { execution_available: true, resource_counts: { traces: 2 }, pending: [], kept_counts: {} };
const job = { deletion_id: "del_1", scope: "project", target_id: "prj_1", status: "requested", reason: null, deleted_rows: 0, requested_at: "2026-03-10T12:00:00Z", completed_at: null };
function form(values = {}) { const f = new FormData(); for (const [k, v] of Object.entries({ scope: "project", target_id: "prj_1", ...values })) f.set(k, v); return f; }
function harness(respond = () => ({})) {
  const calls = [];
  return { calls, ...loadTs("lib/actions/deletion-actions.ts", { "@/lib/api": { membershipRequest: async (...args) => { calls.push(args); return respond(...args); } } }) };
}

test("preview and request reach only the chosen target, and the typed slug goes as written", async () => {
  const h = harness((path) => path.endsWith("preview") ? preview : job);
  assert.deepEqual(await h.previewDeletionAction(form()), { preview });
  assert.deepEqual(await h.requestDeletionAction(form({ scope: "organization", target_id: "org_1", confirm_slug: " team" })), { job });
  assert.deepEqual(h.calls, [["/projects/prj_1/deletion-preview"], ["/organizations/org_1/deletion", "POST", { confirm_slug: " team" }]]);
  for (const crafted of [{ target_id: "../organizations/x" }, { target_id: "" }, { scope: "account" }, { scope: "toString" }]) {
    const refused = harness();
    assert.ok((await refused.requestDeletionAction(form({ confirm_slug: "x", ...crafted }))).error);
    assert.deepEqual(refused.calls, [], JSON.stringify(crafted));
  }
});

test("a conflict shows what is pending now and is never retried alone", async () => {
  const fresh = { ...preview, pending: [{ code: "executions_uncertain", count: 1 }] };
  const h = harness((path) => { if (path.endsWith("preview")) return fresh; throw new Error("API 409: "); });
  const result = await h.requestDeletionAction(form({ confirm_slug: "app" }));
  assert.match(result.error, /Nada foi excluído/); assert.deepEqual(result.preview, fresh);
  assert.equal(h.calls.filter(([, method]) => method === "POST").length, 1);
});

test("errors are fixed, never echo the backend and never claim that nothing happened when that is unknown", async () => {
  for (const [error, pattern] of [["API 401: secret", /conta pessoal/], ["API 403: secret", /owner/], ["API 404: secret", /Não encontrado/],
    ["API 422: secret", /não confere/], ["API 503: secret", /Atualize a página antes/], ["boom secret", /Atualize a página antes/]]) {
    const { error: shown } = await harness(() => { throw new Error(error); }).requestDeletionAction(form({ confirm_slug: "app" }));
    assert.match(shown, pattern); assert.doesNotMatch(shown, /secret/);
  }
});

test("the status page states each outcome and refreshes only while the work runs", async () => {
  const render = async (state) => {
    let refreshing = false;
    const { default: Page } = loadTs("app/app/deletions/[id]/page.tsx", {
      "@/lib/auth": { getSession: async () => ({}) }, "./auto-refresh": { AutoRefresh: () => { refreshing = true; return null; } },
      "@/lib/api": { membershipRequest: async (path) => { assert.equal(path, "/deletions/del%2F1"); if (!state) throw new Error("API 404"); return { ...job, ...state }; } },
    });
    return { html: renderToStaticMarkup(await Page({ params: Promise.resolve({ id: "del/1" }) })), refreshing: () => refreshing };
  };
  for (const [state, pattern, refreshes] of [
    [{ status: "requested" }, /já está fechado para todos/, true], [{ status: "running", scope: "organization", deleted_rows: 1234 }, /já está fechada para todos[\s\S]*1\.234/, true],
    [{ status: "blocked", reason: "foreign_reference" }, /continua fechado[\s\S]*foreign_reference/, false],
    [{ status: "cancelled", reason: "authority_lost" }, /Nada foi apagado/, false], [{ status: "completed" }, /O conteúdo foi apagado/, false], [null, /não encontrada/, false],
  ]) {
    const { html, refreshing } = await render(state);
    assert.match(html, pattern); assert.equal(refreshing(), refreshes, JSON.stringify(state));
  }
});

test("someone left without a project can create one in their organization or in a new one", async () => {
  const run = async (values, respond = () => undefined) => {
    const calls = [];
    const { createWorkspaceAction } = loadTs("lib/actions/workspace-actions.ts", {
      "next/navigation": { redirect: (to) => { throw Object.assign(new Error("redirect"), { to }); } },
      "@/lib/auth": { getSession: async () => ({ user: { name: "Zé Ação" } }) },
      "@/lib/api": { membershipRequest: async (path, method, body) => {
        calls.push([path, method, body]); respond(path, method);
        if (path === "/projects") return { slug: body.slug };
        return method === "POST" ? { id: "org_new", slug: body.slug } : { data: [{ id: "org_1", slug: "team" }] };
      } },
    });
    const data = new FormData(); for (const [k, v] of Object.entries(values)) data.set(k, v);
    const error = await createWorkspaceAction(data).catch((thrown) => thrown);
    return { to: error.to, calls };
  };
  const existing = await run({ organization_id: "org_1", project_name: " Atenção ao Cliente! " });
  assert.equal(existing.to, "/o/team/p/atencao-ao-cliente");
  assert.deepEqual(existing.calls.at(-1)[2], { organization_id: "org_1", name: "Atenção ao Cliente!", slug: "atencao-ao-cliente" });
  const fresh = await run({ organization_id: "", project_name: "日本" });
  assert.match(fresh.calls[1][2].slug, /^ze-acao-[0-9a-f]{8}$/); assert.match(fresh.to, /^\/o\/ze-acao-[0-9a-f]{8}\/p\/projeto$/);
  assert.equal((await run({ project_name: " x " })).to, "/app?error=name");
  for (const [status, code] of [["403", "role"], ["409", "taken"], ["500", "unavailable"]]) {
    const refused = await run({ organization_id: "org_1", project_name: "Novo" }, (path) => { if (path === "/projects") throw new Error(`API ${status}: secret`); });
    assert.equal(refused.to, `/app?error=${code}`);
  }
});
