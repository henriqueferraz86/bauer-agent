# Arquitetura

- `agno_runtime/governance.py`: admissão, aprovação, laço de retry e replan, gates e fechamento.
  O `RunManager` é o registro e garante que o primeiro desfecho vence. Início do run é atômico.
- `agno_runtime/entry.py`: `run_governed` e `continue_governed`, movidos do Kernel. Aceitam os dois.
- `agno_runtime/hooks.py`: envolve todo hook para falhar fechado; `pre_hook` do kill-switch.
- `agno_runtime/cancellation.py`: gerenciador do Agno que lê o status do run no SQLite a cada 0,5 s.
  Membros de time seguem o cancelamento do time.
- `core/kernel/schemas.py` e `entry.py` só reexportam, até a fase 7.
