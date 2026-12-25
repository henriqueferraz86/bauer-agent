"""Sprint 100: o motor nativo saiu; configs, tarefas e telas antigas seguem valendo."""

from __future__ import annotations

import ast
import importlib
import logging
from pathlib import Path

import pytest

from bauer import config_loader
from bauer.config_loader import BauerConfig, ConfigError, config_do_turno

RAIZ = Path(__file__).resolve().parents[1]


def _config(**runtime):
    return BauerConfig.model_validate({"model": {"provider": "ollama", "name": "m"}, "runtime": runtime})


def test_config_da_producao_antiga_sobe_no_agno_com_aviso(caplog):
    config_loader._AVISADAS.clear()
    with caplog.at_level(logging.WARNING, logger="bauer.config"):
        cfg = _config(default_adapter="bauer_native", telegram_default_adapter="Bauer-Native",
                      adapters={"bauer_native": {"enabled": True}, "agno": {"enabled": True}})

    assert cfg.runtime.default_adapter == cfg.runtime.telegram_default_adapter == "agno"
    assert list(cfg.runtime.adapters) == ["agno"]
    assert "runtime.default_adapter" in caplog.text and "Apague do config" in caplog.text


def test_o_aviso_nao_se_repete_a_cada_leitura(caplog):
    config_loader._AVISADAS.clear()
    with caplog.at_level(logging.WARNING, logger="bauer.config"):
        for _ in range(3):
            _config(default_adapter="bauer_native")

    assert caplog.text.count("Motor nativo removido") == 1


def test_adapter_desconhecido_no_telegram_continua_recusado():
    with pytest.raises(ValueError):
        _config(telegram_default_adapter="inventado")


def test_tarefa_agendada_antiga_roda_no_agno():
    from bauer.core.runtime.adapters.factory import get_runtime_adapter, list_runtime_adapters

    assert get_runtime_adapter("bauer_native").name == "agno"
    assert list_runtime_adapters() == ["agno"]


def test_turno_sem_arquivo_de_config_usa_o_modelo_da_sessao(tmp_path, monkeypatch):
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    cfg = config_do_turno(tmp_path / "nao-existe.yaml", "openrouter", "x/y")
    assert (cfg.model.provider, cfg.model.name) == ("openrouter", "x/y")


def test_config_invalido_nao_e_trocado_por_padrao(tmp_path):
    ruim = tmp_path / "config.yaml"
    ruim.write_text("model:\n  provider: inexistente\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        config_do_turno(ruim, "ollama", "m")


def test_nenhum_import_interno_aponta_para_nome_removido():
    """O mypy não olha o corpo de função sem anotação: o ``/stream`` ficou
    importando um nome apagado sem nenhuma ferramenta acusar."""
    ruins = []
    for arquivo in (RAIZ / "bauer").rglob("*.py"):
        pacote = arquivo.relative_to(RAIZ).with_suffix("").parts[:-1]
        for no in ast.walk(ast.parse(arquivo.read_text(encoding="utf-8"))):
            if not isinstance(no, ast.ImportFrom):
                continue
            base = ".".join(pacote[: len(pacote) - no.level + 1]) if no.level else ""
            modulo = ".".join(p for p in (base, no.module) if p)
            if not modulo.startswith("bauer"):
                continue
            try:
                carregado = importlib.import_module(modulo)
            except ImportError as exc:
                if (exc.name or "").startswith("bauer"):
                    ruins.append(f"{arquivo.name}:{no.lineno} {modulo}")
                continue
            for nome in no.names:
                if nome.name == "*" or hasattr(carregado, nome.name):
                    continue
                try:
                    importlib.import_module(f"{modulo}.{nome.name}")
                except ImportError:
                    ruins.append(f"{arquivo.name}:{no.lineno} {modulo}.{nome.name}")
    # Bug antigo: ligar isto faz o daemon executar o quadro sozinho, e quem
    # decide é o operador (plano 069, "Herdado da fase 6").
    ruins = [r for r in ruins if not r.endswith("kanban_db.get_next_ready_task")]
    assert not ruins, ruins
