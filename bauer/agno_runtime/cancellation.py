"""Cancelamento de runs do Agno entre processos (ADR 002, condição 3).

O gerenciador padrão do Agno só enxerga o próprio processo: um ``/cancelar`` do
gateway não alcançava o run do painel. O sinal aqui é o status do run no estado
do Bauer (SQLite), que já é gravado por quem cancela.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from agno.run.cancel import get_cancellation_manager, set_cancellation_manager
from agno.run.cancellation_management.in_memory_cancellation_manager import InMemoryRunCancellationManager
from agno.utils.log import logger

from ..core.runtime.run_manager import TERMINAL_RUN_STATUSES

#: o Agno pergunta a cada evento do stream; o banco é consultado no máximo nesta cadência
INTERVALO_S = 0.5
_INSTALA = threading.Lock()


class BauerCancellationManager(InMemoryRunCancellationManager):
    def __init__(self) -> None:
        super().__init__()
        self._vigiados: dict[str, tuple[Any, float]] = {}
        self._time_de: dict[str, str] = {}

    @contextmanager
    def vigia(self, run_id: str, runtime_root: str | Path | None) -> Iterator[None]:
        """Enquanto dura o run, o status dele no estado do Bauer também cancela."""
        if runtime_root is None:
            yield
            return
        from ..core.runtime.state_store import SqliteStateStore

        self._vigiados[run_id] = (SqliteStateStore(runtime_root), 0.0)
        try:
            yield
        finally:
            store, _ = self._vigiados.pop(run_id, (None, 0.0))
            if store is not None:
                store.close()
            for membro in [m for m, time_id in list(self._time_de.items()) if time_id == run_id]:
                self._time_de.pop(membro, None)

    def _consulta(self, run_id: str) -> None:
        dono = self._time_de.get(run_id, run_id)
        vigiado = self._vigiados.get(dono)
        agora = time.monotonic()
        if vigiado is None:
            return
        store, ultima = vigiado
        if agora - ultima >= INTERVALO_S:
            self._vigiados[dono] = (store, agora)
            try:
                registro = store.latest("runs", dono)
            except Exception as exc:  # noqa: BLE001 — banco ocupado não derruba o run; tenta na próxima
                from ..logging_config import log_suppressed

                log_suppressed("agno_runtime.cancellation", exc)
                return
            # Encerrado por fora de qualquer forma (cancelado, prazo estourado): parar.
            if (registro or {}).get("status") in TERMINAL_RUN_STATUSES:
                super().cancel_run(dono)
        if dono != run_id and super().is_cancelled(dono):
            super().cancel_run(run_id)

    def register_member_run(self, team_run_id: str, member_run_id: str) -> None:
        self._time_de[member_run_id] = team_run_id
        super().register_member_run(team_run_id, member_run_id)

    async def aregister_member_run(self, team_run_id: str, member_run_id: str) -> None:
        self._time_de[member_run_id] = team_run_id
        await super().aregister_member_run(team_run_id, member_run_id)

    def is_cancelled(self, run_id: str) -> bool:
        self._consulta(run_id)
        return super().is_cancelled(run_id)

    async def ais_cancelled(self, run_id: str) -> bool:
        self._consulta(run_id)
        return await super().ais_cancelled(run_id)

    def raise_if_cancelled(self, run_id: str) -> None:
        self._consulta(run_id)
        super().raise_if_cancelled(run_id)

    async def araise_if_cancelled(self, run_id: str) -> None:
        self._consulta(run_id)
        await super().araise_if_cancelled(run_id)


def manager() -> BauerCancellationManager:
    """Gerenciador do processo, instalado no Agno na primeira chamada."""
    with _INSTALA:
        atual = get_cancellation_manager()
        if not isinstance(atual, BauerCancellationManager):
            atual = BauerCancellationManager()
            nivel = logger.level
            logger.setLevel(logging.WARNING)  # o Agno anuncia a troca na tela do usuário
            try:
                set_cancellation_manager(atual)
            finally:
                logger.setLevel(nivel)
        return atual
