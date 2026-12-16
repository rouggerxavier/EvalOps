# Retenção de traces

Cada projeto pode ter um prazo, em dias, para apagar de vez os traces antigos.
**O padrão é desativado** (`projects.trace_retention_days` nulo): sem decisão de um
owner, nenhum trace é removido. Apagar não tem volta. Só um backup recupera o dado.

O prazo conta da data em que a EvalOps recebeu o trace (`created_at`), não do
`started_at` informado pelo cliente. Inclui traces ocultos.

## Ativar, mudar e desativar

Em **Ajustes › Retenção de traces**, visível só para owners: informe o prazo, veja
o impacto e confirme. A mesma operação na API exige JWT pessoal de owner; chaves de
API não são aceitas.

| Rota | Uso |
| --- | --- |
| `POST /v1/projects/{id}/trace-retention/preview` `{"days": 90}` | Corte em UTC e quantos traces já passaram do prazo. Não altera nada. |
| `PUT /v1/projects/{id}/trace-retention` `{"days": 90, "expected_current_days": null, "confirm_historical_deletion": true}` | Grava o prazo, de 1 a 36500 dias. `"days": null` desativa. |

- Ativar ou reduzir sem `confirm_historical_deletion` responde
  `409 retention_confirmation_required`.
- `expected_current_days` diferente do prazo gravado responde
  `409 retention_changed`: outro owner mudou o prazo. Faça a prévia de novo.
- O `PUT` não apaga nada. A remoção acontece na próxima limpeza.
- Toda mudança gera a auditoria `trace_retention.updated`, com o valor antigo e o novo.

A contagem da prévia é um teto: traces em uso, com replay pendente ou citados como
evidência entram na conta, mas não são apagados.

Para parar uma limpeza em andamento, desative a retenção do projeto. O trace que
está sendo apagado termina; os seguintes ficam.

## Quando a limpeza roda

O cron de manutenção do worker roda uma vez por dia, na hora de
`EVALOPS_MAINTENANCE_HOUR` (3 por padrão), no fuso de `EVALOPS_MAINTENANCE_TZ` (UTC
por padrão). Sem worker, agende a CLI.

A primeira limpeza de um projeto antigo pode levar horas. Depois de 240 s o job
registra `maintenance.cron_continues` e a limpeza segue em segundo plano no mesmo
worker, até `maintenance.cron_done`. Reiniciar o worker é seguro: ele termina o trace
atual e o restante fica para a limpeza seguinte. Para não ocupar o worker, faça a
primeira pela CLI.

O log do worker traz as contagens da tabela abaixo em
`maintenance.cleanup.trace_retention`, só dos traces, e em `maintenance.cron_done`,
somadas às das outras limpezas. Uma limpeza interrompida pela parada do worker também
termina com `cron_done`, com as contagens parciais. `maintenance.cron_failed` indica uma
falha que encerrou a limpeza inteira; a seguinte retoma.

```bash
cd apps/api
python -m app.maintenance.cleanup --target trace-retention --json
```

Sem `--apply`, é simulação: conta e não altera nada. Rode-a antes da primeira
limpeza real e compare com a prévia de cada projeto.

```bash
python -m app.maintenance.cleanup --target trace-retention --apply --limit 1000 --json
```

`--limit` é o máximo de traces **removidos**; traces pulados não consomem o limite.
`--target all`, o padrão, inclui a retenção de traces.

| Campo | Significado | Ação |
| --- | --- | --- |
| `scanned` | Traces vencidos examinados | |
| `deleted_rows` | Traces apagados, ou que seriam apagados na simulação | |
| `skipped_busy` | Avaliação, amostragem, replay, outra limpeza ou uma transação presa usa o trace agora | Nenhuma: a próxima limpeza tenta de novo |
| `skipped_pending` | Replay em fila ou em execução | Se persistir por dias, veja [Replay travado](#replay-travado) |
| `skipped_referenced` | Caso, investigação ou execução classificada cita o trace | Nenhuma: ele fica enquanto a citação existir |
| `skipped_unsafe` | Dados que contradizem o projeto ou a organização do trace | Investigue os IDs de `unsafe_ids` (até 100) |
| `errors` | Falha de banco em um trace, desfeita por inteiro | Veja `trace_id` e `error` em `maintenance.cleanup.trace_retention_failed` no log |

A simulação não testa os locks dos workers, então `skipped_busy` é sempre 0 nela.
Com `errors`, a CLI continua nos demais traces e termina com código 1.

### Replay travado

Se o worker cair no meio de um replay, o trace pode ficar em `queued` ou `running`
para sempre, e a retenção não o apaga. O mesmo vale se o cliente enviar
`replay_status` no `metadata` da ingestão. Com o worker parado, ou com a certeza de
que não há job para esse trace, encerre o replay no banco:

```sql
UPDATE traces
SET metadata = jsonb_set(metadata::jsonb, '{replay_status}', '"failed"')::json
WHERE id = '<trace_id>' AND metadata ->> 'replay_status' IN ('queued', 'running');
```

A reserva de custo do replay continua contada no orçamento do mês em que foi feita.

## O que sai e o que fica

Saem, na mesma transação do trace: spans, eventos, avaliações e notas, feedback
humano, sinalizações, registros de amostragem e notificações dessas avaliações.

Ficam:

- cópias em datasets e resultados de experimentos;
- auditoria, exports já gerados e backups. Aplique o prazo deles à parte;
- contadores de uso do mês, inclusive a cota de traces;
- traces ativos citados em `access_label.source_refs`. A leitura dessa evidência
  depende do trace. Um trace oculto já bloqueava a leitura, por isso é apagado.

Consequências esperadas:

- gráficos e relatórios históricos encolhem, porque leem os traces existentes;
- avaliar de novo um trace recente de uma conversa longa usa menos contexto se os
  turnos antigos já foram apagados;
- um dataset criado a partir de traces e ainda não classificado não pode mais ser
  classificado quando a origem é apagada. O mesmo já acontece ao ocultar o trace;
- reenviar um trace apagado com o mesmo `client_trace_id` cria um trace novo e
  consome cota;
- projetos arquivados com prazo continuam sendo limpos.

Para apagar o projeto inteiro, veja [exclusão de projeto](exclusao-projeto-org.md).

## Custo e orçamento do juiz

O custo conhecido das avaliações apagadas passa para
`usage_counters.purged_evaluation_cost_usd`, no mês UTC de cada avaliação, no mesmo
commit da remoção. O orçamento mensal do juiz soma esse campo, então apagar traces
não libera orçamento. Custo desconhecido (`NULL`) continua desconhecido e não vira
zero. `usage_counters.cost_usd` não muda.

## Concorrência

Cada trace tem sua transação e o mesmo advisory lock dos workers. Duas limpezas
simultâneas dividem o trabalho e não duplicam custo. Um lote inicial todo ocupado não
impede o avanço: a busca segue por cursor. Interromper o processo desfaz só o trace
atual. No SQLite o lock vale dentro de um processo; com mais de um, use PostgreSQL.

A limpeza espera no máximo 5 s por uma linha travada e então pula o trace, para não
segurar o projeto. Conecte a API e os workers direto ao PostgreSQL ou por um pool em
modo de sessão: o advisory lock não funciona com pool em modo de transação.

## Publicação

1. Faça backup e aplique a `0024_trace_retention`. Os quatro índices são criados com
   `CONCURRENTLY`, sem bloquear a ingestão, e podem demorar em tabelas grandes. Se a
   criação for interrompida, rode `alembic upgrade head` de novo: índices inválidos
   são refeitos. Com um `pg_dump` em andamento, a criação dos índices espera o backup
   terminar, então não faça os dois ao mesmo tempo. As duas colunas precisam de um lock
   curto em `projects` e `usage_counters`. Se outra transação impedir, a migration
   desiste em 0,5 s com `LockNotAvailable` em vez de parar o tráfego. Rode-a de novo.
2. Atualize a API e os workers, depois a web. Atualize **todas** as instâncias antes
   de ativar um prazo.
   Uma versão antiga ignora o custo transferido e conta menos gasto do que houve.
3. Ative um projeto, confira a simulação e só então os demais.

PostgreSQL reaproveita o espaço liberado com o autovacuum, mas os arquivos não
encolhem sozinhos. Depois de uma primeira limpeza grande, avalie `VACUUM (ANALYZE)`.

## Rollback

Desative a retenção dos projetos e pare os workers antes de voltar o código. O
downgrade da 0024 é recusado com `trace_retention_downgrade_would_lose_evaluation_cost`
se já houver custo transferido, porque o campo é o único registro desse gasto. Nesse
caso mantenha o schema, que é aditivo, e volte só o código, ciente de que a versão
antiga não soma esse custo no orçamento.

O código antigo não conhece a revisão 0024, então o Alembic dele falha com `Can't locate
revision`. Para voltar só o código, troque `EVALOPS_USE_ALEMBIC` para `"0"` em
`docker-compose.prod.yml` e suba sem o serviço `migrate`
(`docker compose -f docker-compose.prod.yml up -d --no-deps api worker`). Pelo mesmo
motivo, uma API antiga que reinicie entre os passos 1 e 2 da publicação não sobe até ser
atualizada.

## Provas

`pytest -q tests/traces/test_trace_retention.py` roda em SQLite. Com
`EVALOPS_OFFLINE_TEST_DATABASE_URL` em `127.0.0.1:15636/offline_test`, roda também em
PostgreSQL 16, junto de `tests/traces/test_trace_retention_concurrency.py` e
`tests/traces/test_trace_retention_migration.py`. O job `migrate-postgres` do CI executa os
três. O E2E da tela está em [apps/web/e2e](../../apps/web/e2e/README.md).
