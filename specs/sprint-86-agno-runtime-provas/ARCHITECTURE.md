# Arquitetura — Sprint 86

- `experiments/agno_fase0/probes.py`: provas com modelo falso. As que envolvem
  mais de um processo usam subprocessos reais e `SqliteDb` em diretório temporário.
- `tests/test_agno_runtime_contract.py`: carrega as provas e fixa o
  comportamento do SDK, inclusive o indesejado (hook que falha aberto), para
  que uma atualização do Agno não o mude em silêncio.
- `agno_capabilities/discovery.py`: passa a ler `tool_access`, onde o
  `GithubTools` do Agno 3.3 declara suas ações.
- `families/catalog_coverage.py`: seis toolkits novos, todos bloqueados ou
  incompatíveis; `sdk_snapshot.json` regenerado.

Nenhum caminho de execução em produção é alterado.
