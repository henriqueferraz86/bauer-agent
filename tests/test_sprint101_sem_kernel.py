"""Sprint 101: o Kernel saiu; o que ``bauer kernel`` fazia está em ``bauer runs``."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bauer import config_loader
from bauer.agno_runtime import Governance, RunRequest
from bauer.cli import app
from bauer.config_loader import BauerConfig
from bauer.core.policy.approvals import ApprovalManager
from bauer.core.policy.engine import PolicyEngine
from bauer.core.runtime.run_manager import RunManager

RAIZ = Path(__file__).resolve().parents[1] / "bauer"
cli = CliRunner()


@pytest.fixture
def pendente(tmp_path, monkeypatch):
    """Um run parado à espera de aprovação, e a raiz de estado dele."""
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    raiz = tmp_path / "rt"
    runs = RunManager(root=raiz)
    regra = [{"id": "r", "operation": "runtime.execute", "action": "ask", "reason": "confirme"}]
    gov = Governance(runs=runs, bus=runs.event_bus, approvals=ApprovalManager(root=raiz, event_bus=runs.event_bus),
                     policy=PolicyEngine(workspace=tmp_path, runtime_root=raiz, rules=regra), heartbeat_interval_s=0)
    out = gov.execute(RunRequest(task="publicar"), executor=lambda _p: pytest.fail("executou sem aprovação"))
    assert out.status == "waiting_approval"
    config = tmp_path / "config.yaml"
    config.write_text(f"model:\n  provider: ollama\n  name: m\nagent:\n  workspace: {(tmp_path / 'w').as_posix()}\n",
                      encoding="utf-8")
    return out, raiz, config


def _status(raiz, run_id):
    return RunManager(root=raiz).get_run(run_id).status


def test_runs_approve_continua_o_run(pendente, monkeypatch):
    out, raiz, config = pendente
    visto = {}

    def roda(self, pedido):
        visto.update(pedido, raiz=Path(self.runtime_policy_root))
        return {"status": "completed", "output": "publicado"}

    monkeypatch.setattr("bauer.core.runtime.adapters.agno_adapter.AgnoRuntimeAdapter.run_agent", roda)
    r = cli.invoke(app, ["runs", "approve", out.approval_id, "--config", str(config), "--state-dir", str(raiz)])

    assert r.exit_code == 0, r.output
    assert "publicado" in r.output and _status(raiz, out.run_id) == "completed"
    assert (visto["task"], visto["run_id"], visto["raiz"]) == ("publicar", out.run_id, raiz)
    assert (visto["agent_spec"]["provider"], visto["agent_spec"]["model"]) == ("ollama", "m")


def test_runs_deny_encerra_o_run(pendente):
    out, raiz, _ = pendente
    r = cli.invoke(app, ["runs", "deny", out.approval_id, "--state-dir", str(raiz)])
    assert r.exit_code == 0 and _status(raiz, out.run_id) == "failed"


def test_runs_cancel_fecha_tambem_a_aprovacao(pendente):
    out, raiz, _ = pendente
    r = cli.invoke(app, ["runs", "cancel", out.run_id, "--state-dir", str(raiz)])
    assert r.exit_code == 0 and _status(raiz, out.run_id) == "cancelled"
    assert ApprovalManager(root=raiz).list("pending") == []


def test_aprovacao_inexistente_falha_sem_rastro_de_pilha(pendente):
    _, raiz, config = pendente
    for acao in (["approve", "nao-existe", "--config", str(config)], ["deny", "nao-existe"]):
        r = cli.invoke(app, ["runs", *acao, "--state-dir", str(raiz)])
        assert r.exit_code == 1 and isinstance(r.exception, SystemExit)


def test_config_antigo_do_kernel_sobe_com_aviso(caplog):
    config_loader._AVISADAS.clear()
    with caplog.at_level(logging.WARNING, logger="bauer.config"):
        cfg = BauerConfig.model_validate({
            "model": {"provider": "ollama", "name": "m"},
            "kernel": {"enabled": True, "fallback_adapters": ["agno"], "max_retries": 2},
            "runtime": {"cli_default_adapter": "agno"},
        })
    assert (cfg.kernel.enabled, cfg.kernel.max_retries) == (True, 2)
    assert "kernel.fallback_adapters" in caplog.text and "runtime.cli_default_adapter" in caplog.text


def test_nada_no_pacote_cita_o_kernel_ou_o_motor_removidos():
    """Só a tradução de config e de adapter antigos pode citar ``bauer_native``."""
    achados = {p.relative_to(RAIZ).as_posix() for p in RAIZ.rglob("*.py")
               if re.search(r"core[./]kernel|bauer_native|bauer kernel", p.read_text(encoding="utf-8"))}
    assert achados == {"config_loader.py", "core/runtime/adapters/factory.py"}
