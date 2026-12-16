# Prévia de exclusão

As prévias consultam o inventário de dados e dependências. Não removem registros,
revogam credenciais ou cancelam jobs. `execution_available` é `true` para projeto e
organização, que têm [exclusão](exclusao-projeto-org.md), e `false` para a conta
pessoal, que não tem.

| Rota GET | Acesso |
| --- | --- |
| `/v1/projects/{project_id}/deletion-preview` | JWT pessoal de owner da organização do projeto |
| `/v1/organizations/{org_id}/deletion-preview` | JWT pessoal de owner da organização |
| `/v1/auth/me/deletion-preview` | JWT pessoal; apenas a própria conta |

Chaves de API não autenticam essas rotas. Um projeto arquivado continua visível
ao owner; para os demais papéis, responde como recurso inexistente.

Para projeto e organização, `pending` lista o que impede a exclusão agora, com os
mesmos códigos do 409 do pedido, e `kept_counts` conta, por tabela, as linhas que
continuam no banco depois dela. O restante de `resource_counts` sai. `dependencies` é
informativo e não impede o pedido.

O retorno inclui contagens, dependências, referências a arquivos gerenciados e
custos conhecidos por origem/período. Não inclui conteúdo de traces, prompts,
senhas, tokens, hashes ou caminhos de arquivos. A prévia da conta informa suas
memberships, quando ela é o último owner e referências que exigem uma decisão
antes da remoção ou anonimização da identidade.

Leases ativos aparecem como trabalho em andamento. Leases, attempts, relatórios
tardios, conciliações e ledger entram no inventário e na contagem de registros protegidos
contra DELETE. Execuções uncertain sem conciliação e reservas unknown
continuam sinalizando possível gasto. O ledger impede o DELETE das linhas de projeto e
organização; por isso a exclusão as mantém sem conteúdo.

Custos desconhecidos não são zero. As fontes de custo podem se sobrepor e não
devem ser somadas entre si. Custos de traces, avaliações e experimentos usam o
mês UTC de criação do registro; o gasto de execução usa a conta do período.
Reservas de orçamento não são tratadas como gasto conhecido. O custo de avaliações
já apagadas pela [retenção de traces](retencao-traces.md) ou pela exclusão de outro
projeto aparece na fonte `organization_purged_evaluation_counter`.

O inventário não adquire locks de escrita. Mudanças concorrentes podem alterar
as contagens durante a consulta. Referências a arquivos não verificam sua
existência física, e a prévia não cobre backups ou cópias de terceiros. A
consulta da conta pode exigir varredura de colunas de atribuição sem índice.

Provas locais: `pytest -q tests/organizations/test_deletion_preview.py tests/organizations/test_membership_permissions.py`.
O CI também executa `pytest -q tests/organizations/test_deletion_preview.py -k pg_cost_periods`
no PostgreSQL16 aprovado, com um schema descartável por caso. O teste local
opcional aceita `DELETION_PREVIEW_TEST_DATABASE_URL` apenas em
`127.0.0.1:15637/evalops_deletion_test`; nenhum schema preexistente é removido.
