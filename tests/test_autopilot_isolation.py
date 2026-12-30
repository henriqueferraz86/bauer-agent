"""Plano 070, fase 0: o porteiro e os comandos do container isolado."""

from __future__ import annotations

import base64
import http.client
import json
import socket
import threading

import pytest

from bauer.autopilot_gate import (
    MAX_OUTPUT_TOKENS, GateLimits, GateRefusal, ModelGate, build_server, gate_from_config, public_ipv4,
)
from bauer.core.workspace.isolated_project import IsolatedProject


def _gate(upstream=None, **limits) -> ModelGate:
    seen: list[tuple[dict, str]] = []

    def answer(body, model):
        seen.append((body, model))
        return {"choices": [], "usage": {"total_tokens": 10, "cost": 0.01}}

    values = {"max_requests": 5, "max_tokens": 100, "max_cost_usd": 1.0, "expires_at": 1000.0, **limits}
    gate = ModelGate("segredo", {"m": upstream or answer}, GateLimits(**values), clock=lambda: 500.0)
    gate.seen = seen  # type: ignore[attr-defined]
    return gate


@pytest.mark.parametrize("limits, reason", [
    ({"max_requests": 1}, "pedidos"), ({"max_tokens": 10}, "tokens"),
    ({"max_cost_usd": 0.01}, "custo"),
])
def test_cada_limite_corta_o_pedido_seguinte(limits, reason):
    gate = _gate(**limits)
    gate.complete({"model": "m", "messages": []})
    with pytest.raises(GateRefusal, match=reason):
        gate.complete({"model": "m", "messages": []})
    assert len(gate.seen) == 1


def test_tempo_esgotado_nao_chega_ao_provedor():
    gate = _gate(expires_at=500.0)
    with pytest.raises(GateRefusal, match="tempo"):
        gate.complete({"model": "m", "messages": []})
    assert gate.seen == []


def test_so_o_modelo_liberado_e_so_os_campos_conhecidos():
    gate = _gate()
    with pytest.raises(GateRefusal, match="não liberado"):
        gate.complete({"model": "caro"})
    gate.complete({"model": "m", "messages": [], "models": ["caro"], "plugins": [1], "max_tokens": 10**9})
    assert gate.seen == [({"messages": [], "max_tokens": MAX_OUTPUT_TOKENS}, "m")]


@pytest.mark.parametrize("usage", [{}, {"total_tokens": 10}, {"total_tokens": 10, "cost": -1}])
def test_gasto_desconhecido_encerra(usage):
    gate = _gate(lambda body, model: {"usage": usage})
    gate.complete({"model": "m"})
    with pytest.raises(GateRefusal, match="gasto desconhecido"):
        gate.complete({"model": "m"})


def test_falha_do_provedor_nao_vaza_detalhe_e_encerra():
    def broken(body, model):
        raise RuntimeError("Bearer sk-secreta")

    gate = _gate(broken)
    with pytest.raises(GateRefusal) as error:
        gate.complete({"model": "m"})
    assert "sk-secreta" not in error.value.reason
    with pytest.raises(GateRefusal, match="gasto desconhecido"):
        gate.complete({"model": "m"})


@pytest.mark.parametrize("answers", [
    ["127.0.0.1"], ["192.168.0.1"], ["10.0.0.1"], ["172.17.0.1"], ["100.64.1.2"], ["169.254.169.254"],
    ["224.0.0.1"], ["93.184.216.34", "192.168.0.1"], [],
])
def test_endereco_interno_recusado(answers):
    with pytest.raises(GateRefusal):
        public_ipv4("x", resolve=lambda *a: [(0, 0, 0, "", (ip, 443)) for ip in answers])


def test_endereco_publico_aceito():
    assert public_ipv4("x", resolve=lambda *a: [(0, 0, 0, "", ("93.184.216.34", 443))]) == "93.184.216.34"


@pytest.fixture
def server():
    located: list[str] = []

    def locate(host):
        located.append(host)
        raise GateRefusal(403, "endereço interno bloqueado")

    running = build_server(_gate(), address=("127.0.0.1", 0), locate=locate)
    running.located = located
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield running
    running.shutdown()
    running.server_close()


def _post(server, path, body, token="segredo"):
    connection = http.client.HTTPConnection(*server.server_address, timeout=10)
    connection.request("POST", path, json.dumps(body), {"Authorization": f"Bearer {token}"})
    response = connection.getresponse()
    status, data = response.status, json.loads(response.read())
    connection.close()
    return status, data


def _connect(server, target, token="segredo"):
    auth = base64.b64encode(f"autopilot:{token}".encode()).decode()
    with socket.create_connection(server.server_address, timeout=10) as sock:
        sock.sendall(f"CONNECT {target} HTTP/1.1\r\nProxy-Authorization: Basic {auth}\r\n\r\n".encode())
        return int(sock.recv(4096).split()[1])


def test_servidor_exige_senha_e_so_atende_modelo(server):
    path = "/v1/chat/completions"
    assert _post(server, path, {"model": "m"})[0] == 200
    assert _post(server, path, {"model": "m"}, token="outra")[0] == 401
    assert _post(server, "/chat", {})[0] == 404
    assert _post(server, path, ["lista"])[0] == 400
    assert _post(server, path, {"model": "m", "stream": True})[0] == 400


def test_tunel_exige_senha_https_e_endereco_publico(server):
    assert _connect(server, "x.test:443", token="outra") == 407
    assert _connect(server, "x.test:22") == 403
    assert server.located == []
    assert _connect(server, "x.test:443") == 403
    assert server.located == ["x.test"]


def test_provedor_desconhecido_nao_sobe():
    with pytest.raises(ValueError, match="não suportado"):
        gate_from_config({"token": "a", "models": [{"provider": "claude", "model": "m"}], "limits": {}})


def _project() -> IsolatedProject:
    return IsolatedProject(run_id="r1", image="bauer-agent:x", token="abc123")


def test_trabalho_so_entra_na_rede_interna_e_sem_privilegio():
    command = _project().worker_command("bauer", "run")
    assert [command[i + 1] for i, item in enumerate(command) if item == "--network"] == ["bauer-auto-r1-interna"]
    assert [command[i + 1] for i, item in enumerate(command) if item == "--mount"] == [
        "type=volume,src=bauer-auto-r1-trabalho,dst=/workspace,volume-nocopy=true"]
    text = " ".join(command)
    for flag in ("--read-only", "--cap-drop ALL", "no-new-privileges:true", "--restart no",
                 "--user 10001:10001", "--memory-swap", "--pids-limit"):
        assert flag in text
    assert "docker.sock" not in text and "--privileged" not in text


def test_rede_interna_nao_da_endereco_ao_host():
    internal = _project().setup_commands()[0]
    assert "--internal" in internal
    assert "com.docker.network.bridge.gateway_mode_ipv4=isolated" in internal


def test_porteiro_recebe_login_so_pela_entrada_padrao():
    command = _project().gate_command()
    assert "--interactive" in command and "abc123" not in " ".join(command)


def test_limpeza_so_toca_no_que_e_desta_execucao():
    for command in _project().cleanup_commands():
        names = [item for item in command[2:] if not item.startswith("--") and item not in {"rm"}]
        assert names and all(name.startswith("bauer-auto-r1-") for name in names)


def test_token_com_caractere_de_url_recusado():
    with pytest.raises(ValueError):
        IsolatedProject(run_id="r1", image="x", token="a@b")
