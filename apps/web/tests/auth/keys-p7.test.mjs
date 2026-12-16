import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const page = readFileSync(
  new URL("../../app/o/[org]/p/[project]/keys/page.tsx", import.meta.url),
  "utf8",
);
const createForm = readFileSync(
  new URL("../../app/o/[org]/p/[project]/keys/CreateKeyForm.tsx", import.meta.url),
  "utf8",
);
const actions = readFileSync(
  new URL("../../app/o/[org]/p/[project]/keys/ApiKeyActions.tsx", import.meta.url),
  "utf8",
);

test("keys: page keeps create flow and authenticated key query", () => {
  assert.match(page, /<CreateKeyForm/);
  assert.match(page, /getApiKeys\(resolved\.project_id\)/);
  assert.match(page, /<ApiKeyActions/);
  assert.match(createForm, /name="project_id"/);
});

test("keys: header and table use system labels", () => {
  assert.match(page, /Chaves de API/);
  assert.match(page, /Situação/);
  assert.match(page, /Nome/);
  assert.match(page, /Prefixo/);
  assert.match(page, /Permissões/);
  assert.match(page, /Último uso/);
});

test("keys: counters and unavailable last-used data come from real payload", () => {
  assert.match(page, /keys\.filter\(\(key\) => !key\.revoked_at\)/);
  assert.match(page, /key\.revoked_at \?/);
  assert.match(page, /Sem dados/);
  assert.doesNotMatch(page, /avgScore/);
  assert.doesNotMatch(page, /errors_7d/);
  assert.doesNotMatch(page, /key\.expires_at/);
  assert.doesNotMatch(page, /last_used_at/);
});

test("keys: create form preserves required fields", () => {
  assert.match(createForm, /name="name"/);
  assert.match(createForm, /name="environment"/);
  assert.match(createForm, /name="scopes" value="ingest" defaultChecked/);
  assert.match(createForm, /name="scopes" value="read" defaultChecked/);
  assert.match(createForm, /name="scopes" value="evaluate"/);
  assert.doesNotMatch(createForm.match(/name="scopes" value="evaluate"[^>]*/)?.[0] ?? "", /defaultChecked/);
});

test("keys: revocation and deletion both require explicit confirmation", () => {
  assert.match(actions, /const action = revoked \? deleteApiKeyAction : revokeApiKeyAction/);
  assert.match(actions, /if \(!confirming\)/);
  assert.match(actions, /\{revoked \? "Excluir" : "Revogar"\}/);
  assert.match(actions, /action=\{action\}/);
  assert.match(actions, /name="key_id"/);
  assert.match(actions, /name="project_id"/);
  assert.match(actions, /Confirmar/);
  assert.match(actions, /Cancelar/);
});

test("keys: status and success states are visible", () => {
  assert.match(page, /qp\.revoked/);
  assert.match(page, /qp\.deleted/);
  assert.match(page, /Chave revogada/);
  assert.match(page, /Chave excluída/);
  assert.match(page, /CopyTextButton/);
  assert.match(page, /badge--ok/);
  assert.match(page, /Revogada/);
  assert.match(page, /Ativa/);
});
