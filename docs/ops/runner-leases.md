# Leases de runner e terminalização

Fatia 3 do F4. O runner registrado pede trabalho, renova o lease e publica o desfecho. A API não executa código. Com a entrega do [runner de fixtures](../runbooks/fixture-runner.md), `dispatch` e `dispatch_available` são true enquanto a policy do projeto e o budget da organização estiverem habilitados. Capabilities anunciam `runner_leases`/`leases_available`. Sem policy e budget habilitados não há plano, admissão nem lease.

## Protocolo

Toda chamada usa somente `X-EvalOps-Runner-Key`. A chave geral `X-EvalOps-Key` ou bearer humano recebe 401 nessas rotas e não há fallback.

1. `POST /v1/runners/{runner_id}/leases` com Idempotency-Key. Resposta `{"lease": null, "retry_after_s": 5}` quando não há trabalho (sem adquirir write locks de projeto/organização quando não há replay, fila ou lease vencido) ou `{"lease": {execution_id, attempt_id, lease_token, expires_at, lease_ttl_s: 60, heartbeat_interval_s: 20, manifest_hash, manifest}}`, com `Cache-Control: no-store`. O token aparece só nessa resposta e o banco guarda apenas o SHA-256. `expires_at` e `lease_ttl_s` respeitam `limits.wall_time_s` + 30 s de folga (`WALL_TIME_GRACE_S`) contados desde `claimed_at`; a folga deixa o runner que termina no limite publicar o terminal. Repetir a mesma chave antes do primeiro heartbeat revalida a execução, reemite o token do mesmo lease e invalida o anterior. Depois do heartbeat ou se a revalidação falhar, a repetição recebe 409.
2. `POST /v1/executions/{id}/attempts/{attempt_id}/heartbeat` com `X-EvalOps-Lease-Token`. Renova a expiração para `min(agora + 60 s, claimed_at + limits.wall_time_s + 30 s)` e devolve `cancel_requested`. O lease fica preso à credencial que o obteve.
3. `POST /v1/executions/{id}/attempts/{attempt_id}/complete` com `{status, exit_reason, capture_status, cost}`. O status é succeeded, failed, timed_out, cancelled ou uncertain. O custo segue `ReportedCost` (provided, unknown ou not_measured). Repetir o mesmo corpo devolve a mesma resposta. Um corpo diferente após o terminal recebe 409.

Uma execução tem um único attempt. Token inválido, attempt divergente, credencial revogada ou expirada, runner desabilitado e owner sem papel retornam todos o mesmo 401.

## Revalidação

Claim, heartbeat e complete revalidam a identidade original selada: chave e principal, ou JWT com versão, jti e expiração. Revalidam também membership, fontes transitivas, runner, policy corrente, budget da organização e reserva ativa. Policy mais permissiva não amplia o manifest selado.

Para uma execução queued, a revalidação confronta também os valores e slots reservados com os limites vigentes. Overspend conhecido impede claim de outra execução ainda queued quando reserva + gasto ultrapassam o orçamento. Gasto ocorrido em outra execução não impede o runner de registrar o custo de um trabalho já running.

O que acontece com uma execução já running quando o owner muda uma configuração:

| Mudança | Execução running | Execução nova ou queued |
| --- | --- | --- |
| Reduzir `max_cost_per_run_usd`, `monthly_budget_usd` ou `max_parallel` (projeto ou organização) | Continua até o fim com a reserva que recebeu | Recusada na admissão ou cancelada no claim |
| Reduzir `max_wall_time_s`, `max_tool_calls` ou `max_tokens` abaixo do manifest | Interrompida: lease lost, execução uncertain | Recusada ou cancelada |
| Retirar o ambiente ou o adapter da policy | Interrompida | Recusada ou cancelada |
| Desabilitar policy ou budget, desabilitar o runner ou revogar a credencial | Interrompida. É o botão de emergência | Recusada ou cancelada |

A interrupção por policy ou budget acontece no próximo replay de claim, heartbeat ou complete. Desabilitar o runner ou revogar a credencial fecha o lease na mesma transação.

- Falha no claim inicial cancela a execução que não começou e libera a reserva com settlement conhecido zero.
- Falha no replay de claim, no heartbeat ou no complete deixa a execução uncertain. Se o complete autenticado pelo runner informar custo `provided`, o gasto informado é preservado e liquidado exatamente uma vez e o slot é liberado; se o custo for `unknown` ou `not_measured`, hold e slot permanecem retidos. O relatório recusado fica como evidência tardia.
- A validade do JWT humano vale também para a execução que ele admitiu. Login e cadastro emitem sessões de 30 dias (`JWT_SESSION_EXPIRE_MINUTES`, em minutos). O limite de 15 minutos só se aplica a tokens criados sem esse prazo, como os dos testes. Sair da conta ou trocar a senha revoga a identidade e interrompe a execução.

## Estados e dinheiro

- O complete aceito encerra o lease e grava o attempt. Custo provided liquida uma única vez pelo ledger existente. Overspend é preservado e gera o aviso `reported_cost_exceeds_reserved_limit`. Custo unknown mantém o hold e nunca vira zero. O relatório terminal é o ack de isolamento e libera o slot.
- Lease expirado (por TTL de 60 s ou por `limits.wall_time_s` + 30 s desde `claimed_at`) sem terminal vira uncertain, com o hold e o slot mantidos. Nenhuma tentativa nova é criada: retry exige novo plano, admissão e reserva. A expiração é detectada de forma preguiçosa, sob lock de projeto, em claim, heartbeat, complete, cancel e conciliação. Não há varredura em background.
- Desabilitar o runner ou revogar a credencial do lease deixa a execução uncertain na mesma transação.
- Cancel em running só registra o pedido. O runner confirma com complete `status=cancelled`. Esse status sem pedido recebe 422. Se o runner terminar com outro status antes do ack, esse desfecho prevalece.
- Um relatório após expiração, cancelamento ou terminal recebe 409 sem mudar o estado. Ele fica em `execution_late_reports`: deduplicado por hash, até 20 por attempt e sem liquidar custo.

## Conciliação pelo owner

Uma execução uncertain com gasto desconhecido retém a reserva e, sem relatório do runner, também o slot. O owner encerra a pendência declarando o custo real, na tela da execução ou pela API:

`POST /v1/executions/{id}/reconciliation` com Idempotency-Key e `{"amount_usd": "0.25", "reason": "..."}`. Responde 201 com `{id, execution_id, amount_usd, reason, created_by, created_at, warnings}`. `GET` no mesmo caminho devolve `{"execution_id", "reconciliation"}`, com `null` quando não há registro.

- Só o owner, com o próprio login. Member e viewer recebem 403, chave de serviço recebe 403 e outra organização recebe 404. Trabalho oculto responde 404 a quem não é owner, como nas outras rotas. O owner concilia também trabalho oculto por restrição de fonte, pela API, sem receber o manifest.
- O custo é obrigatório. Zero vale quando declarado; campo ausente ou nulo recebe 422. O motivo é obrigatório, com até 2000 caracteres.
- O valor liquida a reserva uma única vez, no período em que ela foi feita, e libera o slot. Acima do teto reservado, o valor real é mantido, conta no orçamento daquele período e gera o aviso `reported_cost_exceeds_reserved_limit`.
- É um registro novo em `execution_reconciliations`, imutável. Status uncertain, attempt, lease e relatórios tardios não mudam. Um relatório que chega depois continua sendo só evidência.
- A EvalOps não confere o valor com o provider. O registro guarda quem declarou, quando e por quê.

Recusas, todas 409 e sem efeito:

| Código | Situação |
| --- | --- |
| `execution_lease_may_be_active` | O prazo do lease ainda não terminou. Vale também para o lease que o servidor fechou antes, ao desabilitar o runner ou perder a autorização: o worker só descobre no próximo heartbeat. Um relatório terminal aceito dispensa a espera |
| `execution_not_uncertain` | A execução não começou ou terminou com outro status |
| `execution_already_settled` | O custo já foi liquidado, pelo runner ou por outra conciliação |
| `execution_has_no_reservation` | Captura importada, sem reserva |

Um lease vencido que ninguém tinha percebido é encerrado na mesma transação, então o owner não depende de um runner ou de um cancelamento.

## Proteções no banco

Lock order: projeto, organização, identidade. Guards de banco tornam imutáveis o status terminal, os leases fechados, as colunas seladas, os relatórios tardios e as conciliações, e bloqueiam DELETE em `execution_ledger_entries`, `execution_leases`, `execution_attempts`, `execution_late_reports` e `execution_reconciliations`.

A migration `0023_attempt_delete_guard`, após `0022_organization_invitations`, acrescenta a proteção de DELETE dos attempts em SQLite e PostgreSQL sem alterar os registros existentes. Aplique `alembic upgrade head` em instalações existentes. O downgrade para `0022_organization_invitations` remove somente esse trigger e preserva os dados e as proteções anteriores; após o rollback, attempts voltam a aceitar DELETE direto. Schemas criados pelo ORM recebem o mesmo guard.

## Pendente de decisão (produto)

- Liberar o slot quando o terminal aceito tem custo unknown (hoje libera; o hold fica).
- Execução com outro status terminal e custo unknown: a reserva fica retida no período e a conciliação não se aplica, porque a execução não é uncertain.
- Sweeper em background para running com lease vencido (hoje a detecção é preguiçosa).
- Replay do claim com revalidação falha vira uncertain (o token pode ter sido entregue), não cancelled.

## SDK

```python
lease = runner.claim("RUNNER_ID", idempotency_key="claim-1")
runner.heartbeat(lease)        # a cada 20 s; pare se cancel_requested ou erro HTTP
runner.complete(lease, {"status": "succeeded", "exit_reason": "ok", "capture_status": "complete",
                        "cost": {"state": "provided", "amount_usd": "0.01", "measurement_source": "fixture"}})
```

## Migration e rollback

A migration 0021 é aditiva e cria `execution_leases` e `execution_late_reports`. A `0025_execution_reconciliations` é aditiva e cria `execution_reconciliations`. O downgrade das duas recusa tabelas com dados. Antes de reverter o código, desabilite a policy. Não apague leases, evidência tardia nem conciliações, e não libere hold de gasto unknown para destravar o rollback.
