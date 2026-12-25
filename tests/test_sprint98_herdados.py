"""Itens herdados da fase 3 do plano 069 (sprint 98)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from bauer.autonomous_budget import loop_budget
from bauer.serve_loop import LOOP_CONFIRM_NUDGE, NO_TOOLS_NOTE, run_loop_rounds


class _Ctx:
    def __init__(self) -> None:
        self.users: list[str] = []

    def add_user(self, text: str) -> None:
        self.users.append(text)


def _roda(respostas):
    ctx, fila = _Ctx(), iter(respostas)
    motivo, *_ = run_loop_rounds(
        goal="crie soma.py", ctx=ctx, turn_fn=lambda: next(fila),
        budget=loop_budget(max_minutes=1, max_tool_calls=10, max_cost_usd=None))
    return motivo, ctx.users


def test_sem_nenhuma_ferramenta_o_modelo_e_avisado_de_que_nada_mudou():
    motivo, users = _roda([("Criei o arquivo.", []), ("RESULTADO: PENDENTE", [])])
    assert users[1] == LOOP_CONFIRM_NUDGE + NO_TOOLS_NOTE
    assert motivo == "objetivo_pendente"


def test_com_ferramenta_usada_a_confirmacao_nao_muda():
    _, users = _roda([("", [{"action": "write_file"}]), ("Pronto.", []),
                      ("RESULTADO: CONCLUIDO", [])])
    assert users[1] == LOOP_CONFIRM_NUDGE


@pytest.mark.parametrize("ligado", [True, False])
def test_cabecalho_do_run_avisa_terminal_desligado(monkeypatch, ligado):
    from bauer.commands import run_cmd

    visto: dict = {}
    monkeypatch.setattr("bauer.ui.session_header",
                        lambda *a, **k: visto.update(k) or "")
    limites = SimpleNamespace(approval_mode="yolo", banner_pt=lambda: "x")
    run_cmd._banner(Path("."), "m", "p", limites, True, terminal=ligado)
    assert any("terminal desligado" in m for m in visto["meta"]) is not ligado


def test_benchmark_respeita_shell_enabled(monkeypatch, tmp_path):
    from bauer.commands import _runtime, benchmark_cmd
    from bauer.config_loader import BauerConfig

    cfg = BauerConfig.model_validate({
        "model": {"provider": "openrouter", "name": "x/y"},
        "tools": {"shell_enabled": True}})
    monkeypatch.setattr(_runtime, "_load_or_die", lambda *a: (cfg, None))
    monkeypatch.setattr(_runtime, "_build_client", lambda *a, **k: None)
    routers: list = []

    def _turno(cfg, router, *a, **k):
        routers.append(router)
        return "ok", []

    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_turn", _turno)
    execute = benchmark_cmd._build_executor(tmp_path / "rt", Path("c"), Path("m"))
    (tmp_path / "ws").mkdir()
    execute(SimpleNamespace(prompt="oi", id="s"), tmp_path / "ws")
    assert routers[0]._shell_runner is not None
