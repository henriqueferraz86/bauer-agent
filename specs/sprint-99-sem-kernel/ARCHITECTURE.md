# Arquitetura

- As interfaces de `Governance` e `BauerKernel` são iguais, então a troca é de import. Um PR só, em vez de um
  por grupo: dividir deixaria dois donos do mesmo run em produção entre um PR e outro.
- O registro de runs continua em `runtime_state.sqlite3`, escrito pela `Governance`. O plano previa ler os runs
  do banco do Agno; aprovações, orçamento e auditoria usam esse registro, e o banco do Agno guarda sessões.
  Por isso o histórico antigo não precisou ser arquivado: está no mesmo banco, no mesmo formato.
- `get_runtime_adapter(..., runtime_root=)` leva o estado do Bauer ao adaptador.
- A etapa "evaluating" da barra do CLI vem de `run.validation.started`.
