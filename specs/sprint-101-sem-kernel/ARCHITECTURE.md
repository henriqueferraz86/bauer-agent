# Arquitetura — Sprint 101

- `agno_runtime.Governance` é a dona do ciclo de vida; `tests/test_arquitetura_custodia.py` trava quem mais fecha run.
- `commands/_runtime.monta_governanca` compõe a governança para os comandos que operam runs.
- A seção `kernel:` do config mantém o nome por compatibilidade.
- `agno_turn.fallback_targets` decide os reservas, inclusive em modo local. Cada chamador deixa de filtrar por conta
  própria.
