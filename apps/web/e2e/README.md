# E2E Smoke (Playwright)

Smoke E2E para cada rota refatorada na Phase 8 (`tentativa_refactor`).

## Pré-requisitos

1. Stack local na raiz do repositório: `docker compose up --build --wait`.
   A web fica em `http://127.0.0.1:3000` e a API em `http://127.0.0.1:8001`.
2. Dependências e navegador, em `apps/web`:
   ```bash
   npm ci
   npx playwright install chromium
   ```

As suítes da CI criam o próprio usuário e workspace. Nenhuma depende do seed.

## Rodar

A lista de suítes que a CI roda nessa stack está no job `docker-quickstart` de
`.github/workflows/ci.yml`. Para rodar uma delas, em `apps/web`:

```bash
export E2E_BASE_URL=http://127.0.0.1:3000 E2E_API_BASE_URL=http://127.0.0.1:8001/v1
npm run test:e2e -- --workers=1 smoke.spec.ts
```

`account.spec.ts` só roda com `E2E_ACCOUNT=1`. As suítes que exigem outra API estão no fim deste arquivo.

## O que cobre

Para cada uma das 11 rotas (`overview`, `traces`, `traces/compare`, `evaluations`,
`prompts`, `rubrics`, `datasets`, `experiments`, `keys`, `exports`, `settings`),
verifica:

- Render OK (status 2xx)
- H1 com o título atual em pt-BR
- Sem error boundary visível
- Layout em 1280×900 e 375×900 sem rolagem lateral da página

Cobre também o atalho global `G T` → `/traces` e a gaveta móvel com Enter,
Tab/Shift+Tab, Escape, retorno de foco, navegação e mudança para desktop.

A suíte também falha se a página ficar no carregamento ou mostrar erro, porque essas telas
repetem o mesmo título.

O servidor de desenvolvimento pode entregar a página segundos antes de o React assumir os
campos. Antes de digitar ou clicar, use `formReady` ou `hydrated`, de `e2e/form.ts`.

`form-errors.spec.ts` provoca uma falha nos formulários que mostram o erro na própria tela
e confere que o texto digitado e as seleções continuam lá.

`rerun-replay.spec.ts` repete uma chamada pela página do trace, passa pelo Redis e pelo
worker, e confere o motivo da falha com um provedor que não existe. O caso que termina em
`completed` chama a OpenAI e tem custo. Ele só roda com `OPENAI_API_KEY` no worker e
`E2E_REPLAY_PROVIDER=1`.

Ocultar trace: a suíte sobe a própria API falsa em `127.0.0.1:18161` para simular 401, 403,
404 e 500. Por isso ela não roda na stack da CI. Em dois terminais, em `apps/web`:

```sh
EVALOPS_API_BASE_URL=http://127.0.0.1:18161/v1 EVALOPS_DEV_MODE=1 EVALOPS_DASHBOARD_BEARER_TOKEN=dashboard-fallback npx next dev -p 18160
E2E_HIDE_FAKE_API=1 E2E_BASE_URL=http://127.0.0.1:18160 npm run test:e2e -- --workers=1 hide-trace.spec.ts
```

Convites/memberships: a fixture de contrato é local, fica só em memória e não usa SMTP,
Redis ou banco. Em três terminais dentro de `apps/web`:

```sh
E2E_INVITATIONS=1 node e2e/invitations-fake-api.mjs
EVALOPS_API_BASE_URL=http://127.0.0.1:18145/v1 npm run dev -- --port 13145
E2E_INVITATIONS=1 E2E_BASE_URL=http://127.0.0.1:13145 npm run test:e2e -- e2e/invitations.spec.ts
```

A suíte cobre owner/member/viewer, confirmações por teclado em 375/1280 px,
conflito controlado, expiração e segredo no fragmento. Ela verifica o contrato web;
a prova integrada com backend real e mailbox fake continua sendo um gate separado.

Retenção de traces e exclusão de projeto e organização: API, banco e jobs reais, só com dados sintéticos. Exige um PostgreSQL 16
descartável em `127.0.0.1:15636/offline_test`. Em três terminais, o primeiro em `apps/api` e os
outros em `apps/web`:

```sh
E2E_RETENTION=1 EVALOPS_OFFLINE_TEST_DATABASE_URL=postgresql+psycopg://offline_test:offline_test@127.0.0.1:15636/offline_test python tests/traces/retention_e2e_server.py
EVALOPS_API_BASE_URL=http://127.0.0.1:18148/v1 npm run dev -- --port 13148
E2E_RETENTION=1 E2E_BASE_URL=http://127.0.0.1:13148 npm run test:e2e -- --workers=1 e2e/trace-retention.spec.ts e2e/deletion.spec.ts
```

Cobre, em 375/1280 px, prévia, confirmação por teclado, conflito entre owners, limpeza, aumento
e desativação do prazo, e a ausência do card para quem não é owner. Na exclusão cobre pendência,
slug errado, pendência surgida com o diálogo aberto, acompanhamento até o fim e o recomeço de quem
ficou sem projeto ou sem organização. Os dois arquivos zeram o mesmo servidor, por isso
`--workers=1`. `E2E_RETENTION_ARTIFACTS` indica uma pasta para as capturas.
