# Exclusão de projeto e de organização

Um owner apaga de vez o conteúdo de um projeto ou de uma organização inteira. **Não
há como desfazer.** Só um backup recupera o dado. Fica o registro financeiro: ledger,
contas, reservas, contadores de uso e as linhas que o banco protege contra DELETE. A
exclusão de conta pessoal não existe.

## Pedir

Em **Ajustes**, no fim da página, só para owners: veja o que será apagado, digite o
identificador (slug) e confirme. A tela seguinte acompanha o andamento. A mesma
operação na API exige JWT pessoal de owner; chaves de API não são aceitas.

| Rota | Uso |
| --- | --- |
| `GET /v1/projects/{id}/deletion-preview` e `GET /v1/organizations/{id}/deletion-preview` | [Prévia](deletion-preview.md): o que existe, o que fica (`kept_counts`) e o que impede (`pending`). Não altera nada. |
| `POST /v1/projects/{id}/deletion` `{"confirm_slug": "meu-projeto"}` | Aceita a exclusão do projeto. Responde 202 com o `deletion_id`. |
| `POST /v1/organizations/{id}/deletion` `{"confirm_slug": "minha-org"}` | O mesmo para a organização e todos os projetos dela. |
| `GET /v1/deletions/{deletion_id}` | Situação. Para quem pediu ou para um owner atual da organização. |

- Slug diferente responde `422 confirmation_mismatch`.
- Repetir o pedido devolve o mesmo `deletion_id`, mesmo depois de concluído.
- O aceite fecha o projeto na mesma transação. Telas, API, chaves, runners e ingestão
  passam a responder como se ele não existisse. Uma requisição autorizada um instante
  antes é recusada ao gravar; o que ela consegue gravar, como um item de dataset, sai
  com o resto. Uma organização fechada some para todos os membros.

### Pendências

O pedido responde 409 e não altera nada enquanto houver:

| `pending[].code` | O que fazer |
| --- | --- |
| `executions_in_flight` | Espere ou cancele as execuções em `queued` e `running` |
| `execution_leases_active` | Espere o runner terminar ou cancele a execução. O lease de um runner morto vence, mas só é encerrado quando alguém cancela ou outro runner pede trabalho |
| `execution_reservations_held` | Reserva de orçamento ainda aberta: cancele a execução |
| `executions_uncertain` | Execução `uncertain` com gasto desconhecido. Um owner [concilia a execução](runner-leases.md#conciliação-pelo-owner) |
| `writes_in_flight` | Outra transação grava no projeto agora, como um experimento rodando. O pedido espera até 5 s por vez e desiste. Tente de novo; sob ingestão contínua, revogue as chaves ou pause os clientes antes |

Uma execução que terminou com outro status e custo desconhecido não impede o pedido,
porque não há como conciliá-la. A reserva dela continua `unknown` depois da exclusão e
segue retida no orçamento de execução da organização naquele mês.

Avaliações, amostragem e replays não impedem o pedido. O trace em uso é pulado, e a
exclusão volta a ele quando o worker terminar. Nenhuma avaliação e nenhum replay novo
chama provedor depois do aceite.

## Como o conteúdo sai

O worker avança as exclusões aceitas a cada minuto, por até 200 s por vez
(`run_deletions_job`). Cada lote tem seu commit, e cada passo procura o que ainda
resta. Uma queda perde só o lote atual, e a execução seguinte continua. Um advisory lock impede
dois workers na mesma exclusão.

Um disparo que esperou mais de um minuto na fila desiste, para não acumular atrás de uma
exclusão longa. Com a fila do worker sempre atrasada, a exclusão só avança na manutenção
diária ou por `python -m app.maintenance.cleanup --target deletions`.

Antes de apagar a primeira linha, o worker confere de novo se quem pediu ainda é
owner. Se não for, a exclusão é cancelada (`authority_lost`), nada é apagado e o
projeto reabre. Depois do início não há cancelamento.

| `status` | Significado |
| --- | --- |
| `requested` | Aceito; nada foi apagado ainda |
| `running` | Apagando, ou à espera de um trace em uso |
| `blocked` | Parado por `reason`; precisa de alguém. A manutenção diária tenta de novo |
| `cancelled` | Quem pediu perdeu a autoridade antes do início |
| `completed` | Terminou |

| `reason` | Causa e ação |
| --- | --- |
| `foreign_reference` | Uma linha de outro projeto ou organização aponta para o conteúdo. Nada do outro lado é tocado. Corrija a linha |
| `unsafe_export_file` | O arquivo do export é um link ou foi gravado em outra pasta, conforme `export_jobs.file_path`. Remova-o à mão e limpe esse campo da linha |
| `export_file_not_removed` | O sistema não deixou apagar o arquivo. Corrija a permissão |
| `authority_lost` | Só em `cancelled` |

Depois de corrigir, um owner pede de novo pela API (o mesmo POST devolve o mesmo job e
o retoma) ou alguém roda a CLI. Sem worker, ela é o único caminho. A API e quem executa a
exclusão precisam enxergar a mesma pasta de exports, com o mesmo `EVALOPS_EXPORTS_DIR`,
como nos arquivos Compose: um arquivo em outro disco não é encontrado.

```bash
cd apps/api
python -m app.maintenance.cleanup --target deletions --json
```

Sem `--apply`, só conta as exclusões abertas. Com `--apply`, avança todas, inclusive as
paradas. `--limit` limita exclusões, não linhas. Em `skipped_unsafe` e `unsafe_ids`
estão as que continuam paradas; em `skipped_busy`, as que esperam um trace em uso.
`--target all`, o padrão, inclui as exclusões.

Um replay na fila ou em execução tem 10 minutos, desde o aceite, para devolver a
reserva dele. Depois disso o trace sai e a reserva continua contada no orçamento.

## O que sai e o que fica

Sai de cada projeto: traces com spans, eventos, avaliações, notas, feedback e
sinalizações; amostragem; notificações; exports e os arquivos deles; prompts, rubricas
e avaliadores; datasets, snapshots e predições; experimentos e comparações; avaliações
de tarefa e métricas; casos e investigações; chaves de API e identidades de serviço;
planos, agendamentos e políticas de execução; runners e credenciais que nunca tiveram
lease; execuções sem tentativa, lease, reserva nem ledger; recibos de idempotência; e
a auditoria do projeto.

Sai também da organização: convites, memberships, assinatura e o plano próprio dela,
revisões de orçamento de execução, registros de exclusões anteriores e toda a auditoria.

Fica:

- `execution_ledger_entries`, `execution_reservations`, `project_execution_accounts`,
  `organization_execution_accounts` e `usage_counters`;
- `execution_reconciliations`: valor, data, autor e motivo de cada conciliação;
- `execution_attempts`, `execution_leases` e `execution_late_reports`, protegidas contra
  DELETE como as conciliações, e as linhas de que elas e o ledger dependem: `executions`, `runners` e `runner_credentials`;
- `projects` e `organizations` sem nome, descrição nem slug, só para sustentar as referências;
- em `audit_logs`, um único registro `project.deleted` ou `organization.deleted`: quem,
  quando e o ID. `deletion_jobs` guarda o mesmo, com o total de linhas;
- as contas de usuário, todas.

**Conteúdo que permanece.** As linhas protegidas não são alteradas, e algumas guardam
conteúdo ou dado pessoal: `executions.manifest_content`, `execution_attempts.result_content`,
`execution_late_reports.content`, `execution_reconciliations.reason` (texto livre do
owner), o nome e as capacidades do runner, e os IDs de usuário
em `created_by`, `owner_user_id` e `actor_id`. A credencial de runner que teve lease
perde prefixo e hash e fica revogada. A prévia mostra quantas linhas ficam antes da confirmação.

Fora do alcance: backups, arquivos já baixados, cópias em terceiros (provedores de
modelo, e-mail, logs) e arquivos de export sem linha no banco, deixados por uma queda
antiga.

Dois casos da auditoria gravada antes desta versão, que some por inteiro só com a organização:

- a 0026 anota o projeto nos registros cujo trace ainda existe. Os de traces que a
  retenção já tinha apagado não dizem o projeto e ficam. Eles podem trazer texto livre:
  a nota de uma sinalização e as variáveis de um replay;
- uma sinalização em lote que misturou projetos pela API tem um só registro, atribuído ao
  projeto do primeiro trace, e sai ou fica com ele. Agora cada projeto tem o seu.

## Custo e orçamento

O custo conhecido de avaliações e experimentos passa para
`usage_counters.purged_evaluation_cost_usd`, no mês UTC de cada um, no mesmo commit da
remoção. Apagar um projeto não libera orçamento do juiz para os outros. Custo
desconhecido continua desconhecido e não vira zero. Os demais contadores não mudam.

## Publicação

1. Faça backup e aplique a `0026_project_org_deletion`: uma coluna em `organizations`,
   a tabela `deletion_jobs`, três índices criados com `CONCURRENTLY` e o projeto nos
   registros antigos de auditoria. Valem as mesmas regras de lock e de repetição da
   [0024](retencao-traces.md#publicação).
2. Atualize a API e os workers, depois a web. Atualize **todas** as instâncias antes de
   aceitar a primeira exclusão. Uma versão antiga não conhece organização fechada e
   ainda grava em projeto fechado.

PostgreSQL reaproveita o espaço com o autovacuum, mas os arquivos não encolhem sozinhos.

## Rollback

Voltar o código não recupera dados. O downgrade da 0026 é recusado com
`deletion_downgrade_would_reopen_deleted_targets` se houver qualquer exclusão que não
tenha sido cancelada. Nesse caso mantenha o schema, que é aditivo, espere as exclusões
terminarem e volte só o código, com `EVALOPS_USE_ALEMBIC` em `"0"`, como no
[runbook da retenção](retencao-traces.md#rollback). O código antigo mostra a organização
excluída a ninguém, porque as memberships saíram, mas não protege uma exclusão em andamento.

## Provas

`pytest -q tests/organizations/test_deletion.py` roda em SQLite. Com
`EVALOPS_OFFLINE_TEST_DATABASE_URL` em `127.0.0.1:15636/offline_test`, roda também em
PostgreSQL 16, junto de `tests/organizations/test_deletion_concurrency.py` e
`tests/organizations/test_deletion_migration.py`. O job `migrate-postgres` do CI executa os três. Os
testes preenchem todas as tabelas em dois projetos e em outra organização, e comparam
linha a linha o que não podia mudar. Uma tabela nova sem linha sintética falha até ser
classificada como "sai" ou "fica". O E2E da tela está em
[apps/web/e2e](../../apps/web/e2e/README.md).
