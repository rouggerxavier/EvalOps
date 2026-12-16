# Runner de fixtures

Runbook da fatia 4 do F4. O comando `evalops runner-fixture` obtém um lease, executa um harness local de dois turnos com modelo e ferramentas falsos e publica o desfecho. Ele usa o [protocolo de leases](../ops/runner-leases.md) sem alterá-lo.

Nenhum provider é chamado e nenhum valor é cobrado. Os custos vêm do arquivo de fixture e servem para exercitar reserva, settlement e incerteza. A web mostra esse gasto como `(simulado)`.

**O gasto simulado consome o teto mensal de verdade.** Ele é liquidado no mesmo ledger das outras execuções e soma no limite do projeto e da organização. Use uma organização separada, ou valores pequenos no fixture, para não bloquear execuções reais no mesmo mês.

Este runner não prova o comportamento de um agente real, e o EvalOps não oferece sandbox gerenciado.

## Como funciona

| Processo | Tem | Não tem |
| --- | --- | --- |
| Supervisor (`evalops runner-fixture`) | Chave do runner, acesso à API, fixture, limites do manifest | Chave de provider |
| Harness (processo filho) | Laço do agente, entrada e saída padrão | Chave, variáveis do EvalOps, rede, arquivos do host |

Toda chamada de modelo ou ferramenta é um pedido do harness ao supervisor. O supervisor confere o limite antes de cada efeito, responde com o fixture e grava um diário local.

O harness roda com `docker run --network none --read-only --cap-drop ALL --security-opt no-new-privileges --user 65534:65534 --memory 256m --cpus 1 --pids-limit 64`, sem montar arquivos e com as variáveis de proxy vazias, para o Docker não copiar as do host. Antes da primeira chamada, ele verifica se existe rota de rede. Se existir, a execução falha com `policy:egress_not_denied`.

`--image` aceita uma imagem local que tenha `python` no PATH e não defina `ENTRYPOINT`. Outra imagem falha depois do claim. O runner resolve a tag uma vez, executa pelo ID e grava esse ID na evidência.

`--isolation process` roda o harness sem container. Use essa opção só para desenvolver: ela **não** nega a rede, e o relatório registra `isolation=process`.

## Preparar

1. Instale o SDK (`python -m pip install ./packages/sdk-python`) e baixe a imagem uma vez: `docker pull python:3.12-slim`. O runner nunca baixa imagens durante um lease.
2. Como owner, abra Avaliações > Execuções e evidências > Gerenciar runners. Habilite o budget da organização e a política do projeto com o adapter `{"id": "evalops-fixture", "version": "1"}`.
3. Registre um runner com o mesmo adapter e crie uma credencial. Copie a chave para `EVALOPS_RUNNER_KEY`.
4. Para admitir a execução, use uma chave de serviço com `read,write,evaluate`. Um login humano também serve, mas a validade dele vale para a execução: sair da conta ou trocar a senha a interrompe.

`dispatch` e `dispatch_available` ficam `true` enquanto a política e o budget estiverem habilitados. Isso significa que runners registrados podem obter trabalho da fila. A API continua sem executar código.

## Executar

```bash
export EVALOPS_API_URL=http://localhost:8001/v1
export EVALOPS_API_KEY=...      # chave de serviço
export EVALOPS_RUNNER_KEY=...   # credencial do runner
export PROJECT=... RUNNER=... SNAPSHOT=... MODEL=...
```

Gere o plano. O hash do arquivo de fixture sela turnos, estado inicial, respostas e ferramentas, por isso aparece nos dois campos:

```bash
python - <<'PY'
import hashlib, json, os
from evalops import Client

client = Client(api_key=os.environ["EVALOPS_API_KEY"], api_url=os.environ["EVALOPS_API_URL"])
snapshot = client.get_snapshot(os.environ["SNAPSHOT"])
fixture = "sha256:" + hashlib.sha256(open("examples/fixture-runner/two-turn.json", "rb").read()).hexdigest()
config = "sha256:" + hashlib.sha256(b"fixture").hexdigest()
json.dump({"runner_id": os.environ["RUNNER"], "manifest": {
    "mode": "agent_behavioral", "environment": "dev", "snapshot_id": snapshot["id"], "snapshot_hash": snapshot["content_hash"],
    "candidate": {"application_ref": "fixture@1", "code_commit": "fixture", "code_dirty": False, "config_digest": config,
                  "model_versions": [os.environ["MODEL"]]},
    "adapter": {"id": "evalops-fixture", "version": "1", "environment_digest": config, "runtime": "python:3.12-slim"},
    "initial_state_digest": fixture, "fixture_digests": [fixture],
    "limits": {"max_cost_usd": "0.01", "wall_time_s": 120, "max_tool_calls": 2, "max_tokens": 1000, "max_parallel": 1},
}}, open("plan.json", "w"))
PY
```

Sele, admita e execute. Cada linha imprime JSON; use o `id` do plano na segunda:

```bash
evalops execution-plan-create --project "$PROJECT" --file plan.json --idempotency-key plano-1 --json
evalops execution-start --project "$PROJECT" --plan PLAN_ID --idempotency-key admissao-1 --json
evalops runner-fixture "$RUNNER" --fixture examples/fixture-runner/two-turn.json --evidence-dir ./evidencias --json
```

O runner processa no máximo uma execução por chamada. Fila vazia imprime `{"lease": null}`. O código de saída é 0 para `succeeded` ou fila vazia, 1 para outro desfecho ou relatório recusado, e 2 para erro de uso, fixture inválido, isolamento não confirmado ou falha ao gravar a evidência. Neste último caso, o relatório pode já ter sido aceito: confira o status na tela.

Confira o resultado em Avaliações > Execuções e evidências: status, reserva retida, gasto conhecido, lease, tentativa e ledger.

## Desfechos

| Status | Motivo | Dinheiro |
| --- | --- | --- |
| `succeeded` | `fixture_completed` | Custo declarado é liquidado e a sobra da reserva é liberada |
| `failed` | `policy:*`: limite, rede ou manifest não suportado. `data:*`: fixture ausente ou hash divergente. `infra:*`: harness encerrou, quebrou o protocolo ou não entregou uma saída por turno; `infra:supervisor_error`: erro inesperado do próprio runner, como disco cheio. `operator:interrupted`: Ctrl+C no runner | Custo conhecido é liquidado |
| `timed_out` | `policy:wall_time_s` | Igual a `failed` |
| `cancelled` | `operator:cancel_requested` | Igual a `failed` |
| `uncertain` | `infra:lease_*`, `policy:unreported_charge` ou lease vencido | Gasto desconhecido mantém a reserva |

Dois prazos valem durante todo o trabalho: `wall_time_s` e o lease. `wall_time_s` conta do primeiro claim que pode ter chegado à API. O lease conta do mesmo ponto até o primeiro heartbeat aceito e, depois, do envio do último aceito. O que vencer primeiro encerra o harness, mesmo que a API aceite a conexão e não responda. O relógio conta o tempo em que o computador dormiu: ao acordar depois do prazo, nenhuma outra chamada começa.

Se uma chamada de modelo é interrompida no meio, ou se o provider falso não informa o custo, o gasto é `unknown`, nunca zero. Nesse caso, nenhuma outra chamada de modelo começa.

### O worker morreu

1. O harness perde a entrada padrão e encerra sozinho.
2. Até o lease vencer (60 s), a tela mostra `Em execução`. Depois, mostra `Sem sinal do runner`.
3. O próximo contato de um runner, um pedido de cancelamento ou a conciliação pelo owner muda o estado para `Incerta`. Não há varredura em background.
4. A reserva e o slot continuam retidos. Rodar o runner de novo não repete a chamada: o primeiro heartbeat, enviado antes do harness, impede a API de reemitir o lease.

Com `max_parallel=1`, o projeto fica bloqueado até o owner [conciliar](../ops/runner-leases.md#conciliação-pelo-owner): na tela da execução, informe o custo real e o motivo. Para este runner, o custo é a soma de `cost_usd` nos eventos `model_finished` da evidência local. Se a última chamada só tem `model_started`, some também o `cost_usd` dela no fixture. São valores declarados: nada foi cobrado de verdade. Um `cost_usd` nulo simula um provider que não informa o custo: declare 0 para essa chamada e diga isso no motivo. Não apague nem edite registros para destravar.

### Interromper com Ctrl+C

Durante o trabalho, o primeiro Ctrl+C encerra o harness e publica `failed` com `operator:interrupted` e o custo conhecido. Se a API estiver fora, o runner tenta publicar até o lease vencer. Um Ctrl+C enquanto o harness inicia ou enquanto o runner encerra e publica, ou um segundo Ctrl+C, sai sem relatório. Nesse caso, a execução fica incerta quando o lease vencer.

### Cancelar

Use o botão na tela ou `evalops execution-cancel EXECUTION_ID`. O runner percebe no próximo heartbeat, em até 20 s; `--heartbeat-s 5` reduz essa espera. Ele encerra o container, confirma que o container sumiu e só então confirma o cancelamento. Se não conseguir confirmar, não envia relatório, e a execução termina incerta.

## Evidência local

`--evidence-dir` recebe um arquivo `ATTEMPT_ID.jsonl` por tentativa, com hashes, nomes de ferramentas, tokens e custos. Ele não contém a chave, o token do lease nem o texto das mensagens. O primeiro evento, `started`, registra os hashes do manifest e do fixture, o isolamento e o ID da imagem (`null` com `--isolation process`). O mesmo manifest, o mesmo fixture e o mesmo ID de imagem produzem o mesmo `evidence=sha256:...`, que também fica no motivo de saída guardado pela API. O ID da mesma imagem pode mudar entre instalações do Docker. Depois de uma falha de gravação, o arquivo pode ter uma linha que não entrou no hash.

Preserve esses arquivos. Um `ATTEMPT_ID.jsonl` existente impede que a mesma tentativa rode outra vez.

O runner repete a publicação até o lease vencer. Se a API continuar fora, o desfecho e o custo ficam só nesse arquivo, e a execução vira incerta quando o lease vencer.

## Limites

- O runner não lê o snapshot e não publica predições nem traces. O protocolo atual só aceita status, motivo, captura e custo.
- `environment_digest`, commit e versões do manifest são declarações de quem criou o plano. O runner confere adapter, modo, repetições e hash do fixture.
- Um fixture tem no máximo 250 kB. O runner recusa arquivo malformado antes do claim, mas respostas ou ferramentas que faltam no roteiro só aparecem durante a execução, como `data:*`. Uma conversa que passa de 1 MB, por repetir um resultado grande, falha com `infra:harness_protocol`.
- Se o arquivo de evidência não puder ser criado logo depois do claim, o runner mostra o erro e não envia relatório. A execução fica incerta quando o lease vencer.
- O ID da imagem prova qual imagem local rodou, não que ela seja confiável.
- Se a API reemite o token porque uma cópia atrasada do claim chegou depois, o runner repete o claim uma vez. Uma segunda troca antes do primeiro heartbeat encerra a execução como incerta, sem iniciar o harness.
- Uma chamada em andamento quando o computador dorme só é interrompida quando ele acorda. No Windows, o relógio usado é o `time.monotonic()` do Python, e o runner não foi testado nesse sistema.
- A contenção é a do Docker do host. Ela não foi avaliada contra código hostil.
- Um piloto com aplicação e provider reais continua separado e depende de autorização.

## Reproduzir as provas

```bash
docker run -d --rm --name evalops-f4-fixture-pg --memory 384m --tmpfs /var/lib/postgresql/data -e POSTGRES_USER=evalops -e POSTGRES_PASSWORD=evalops -e POSTGRES_DB=evalops_leases_test -p 127.0.0.1:15639:5432 postgres:16-alpine
docker run -d --rm --name evalops-f4-fixture-redis --memory 64m -p 127.0.0.1:18686:6379 redis:7-alpine
cd apps/api
EVALOPS_LEASES_TEST_DATABASE_URL=postgresql+psycopg://evalops:evalops@127.0.0.1:15639/evalops_leases_test \
EVALOPS_FIXTURE_TEST_REDIS_URL=redis://127.0.0.1:18686/0 \
  .venv/bin/python -m pytest -q tests/tasks/test_fixture_runtime_postgres.py
docker stop evalops-f4-fixture-pg evalops-f4-fixture-redis
```

As provas cobrem custo exato, claim duplicado que chega atrasado, `SIGKILL` após o gasto, cancelamento e Ctrl+C durante uma ferramenta e rede negada, com um controle positivo na rede padrão do Docker. O CI roda as mesmas provas no job `migrate-postgres`. A E2E `apps/web/e2e/fixture-runtime.spec.ts` repete custo, `SIGKILL` e cancelamento na tela, em 375 e 1280 px, e espera o lease real de 60 s.

## Desligar

Desabilite a política do projeto ou o budget da organização. Novos planos, admissões e leases param, e `dispatch` volta a `false`. Uma execução em andamento fica incerta no próximo heartbeat. Nenhuma migration acompanha esta entrega, então reverter o código preserva leases, ledger e evidência.
