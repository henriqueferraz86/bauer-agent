"""Testes de inicialização para bauer/commands/agent_cmd.py.

Cobre: import correto pós-P4, erros de config ausente, flags de CLI,
       subcomandos registrados e listagem de agentes.
NÃO cobre o loop interativo do agente (requer input real do terminal).
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("typer")
from typer.testing import CliRunner

from bauer.cli import app

runner = CliRunner()


# ─── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def cfg_path(tmp_path: Path) -> Path:
    c = tmp_path / "config.yaml"
    c.write_text(
        "agent:\n  name: Test\n  workspace: ./workspace\n"
        "model:\n  provider: ollama\n  name: qwen2.5:3b\n"
        "  requested_context: 8192\n  minimum_context: 4096\n"
        "  auto_downgrade_context: true\n"
        "ollama:\n  host: http://localhost:11434\n  timeout_seconds: 10\n  api_key: ''\n"
        "openai:\n  host: http://localhost:1234\n  timeout_seconds: 30\n  api_key: ''\n"
        "runtime:\n  profile: low\n  ram_limit_mb: 4096\n  safety_margin_mb: 512\n"
        "logging:\n  level: info\n  file: null\n"
        "tools:\n  shell_enabled: false\n  safe_mode: true\n"
        "  timeout_seconds: 30\n  max_output_kb: 50\n"
        "serve:\n  host: 0.0.0.0\n  port: 8000\n  api_key: ''\n  workers: 1\n",
        encoding="utf-8",
    )
    return c


# ─── Import / atributos esperados pós-refactor P4 ─────────────────────────────


def test_agent_module_importable():
    """Garantia de import pós-refactor P4: agent_app deve estar acessível."""
    from bauer.commands import agent_cmd
    assert hasattr(agent_cmd, "agent_app")


# ─── CLI help / subcomandos registrados ───────────────────────────────────────


def test_agent_help_works():
    """bauer agent --help deve sair com código 0 e mostrar o nome do grupo."""
    result = runner.invoke(app, ["agent", "--help"])
    assert result.exit_code == 0
    assert "agent" in result.output.lower()


def test_agent_subcommands_registered():
    """Subcomandos create, list, run, delete devem aparecer no --help."""
    result = runner.invoke(app, ["agent", "--help"])
    assert result.exit_code == 0
    output_lower = result.output.lower()
    # Verifica os subcomandos confirmados em agent_cmd.py (linhas 556, 577, 612, 913)
    assert "create" in output_lower
    assert "list" in output_lower
    assert "run" in output_lower
    assert "delete" in output_lower


def test_agent_session_header_mostra_contexto_da_sessao():
    """O chat interativo deve expor o novo cabeçalho, não só o `bauer run`."""
    from bauer import ui
    from bauer.commands.agent_cmd import _agent_session_header

    ui.configure(mode="rich", emojis=True)
    rendered = ui.render_str(_agent_session_header(
        workspace=Path("C:/projetos/demo"),
        model="qwen3-coder:30b",
        provider="ollama",
        tool_count=12,
        tool_mode="native",
        local=True,
        resumed=False,
    ), 120)

    assert "BAUER AGENT" in rendered
    assert str(Path("C:/projetos/demo")) in rendered
    assert "ollama / qwen3-coder:30b" in rendered
    assert "12 tools" in rendered
    assert "native" in rendered
    assert "local" in rendered


# ─── agent list (sem agentes criados) ─────────────────────────────────────────


def test_agent_list_empty(tmp_path: Path):
    """bauer agent list sem agents.yaml deve mostrar mensagem de lista vazia sem traceback."""
    agents_file = tmp_path / "agents.yaml"  # não existe — registry vazio
    result = runner.invoke(app, ["agent", "list", "--agents", str(agents_file)])
    assert result.exception is None
    assert result.exit_code == 0
    assert "Traceback" not in result.output


# ─── agent missing config ─────────────────────────────────────────────────────


def test_agent_missing_config_exits_cleanly(tmp_path: Path, monkeypatch):
    """bauer agent sem config.yaml deve sair com erro claro, não traceback."""
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "empty"))
    result = runner.invoke(app, [
        "agent",
        "--config", str(tmp_path / "nao_existe.yaml"),
    ])
    assert result.exit_code != 0
    # Não deve expor traceback Python ao usuário
    assert "Traceback" not in result.output


# ─── agent run-one --agent (especialista) ─────────────────────────────────────
# Regressão: delegate_task passava a tarefa direto pro CLI sem nenhum system
# prompt, mesmo quando um agent_name apontava pra um especialista LOCAL — a
# "especialização" não fazia diferença nenhuma na resposta.


@pytest.fixture
def run_one(monkeypatch, tmp_path, modelo_agno):
    """Invoca o comando com config real e modelo roteirizado, em pasta própria."""
    from agno.models.response import ModelResponse

    config = tmp_path / "config.yaml"
    config.write_text("model:\n  provider: openrouter\n  name: m1\n", encoding="utf-8")
    models = tmp_path / "models.yaml"
    models.write_text("models: {}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    modelo_agno.passos = [ModelResponse(role="assistant", content="resposta final")]

    def invoca(*args):
        return runner.invoke(app, ["agent", "run-one", *args, "--config", str(config), "--models", str(models)])

    invoca.modelo, invoca.pasta = modelo_agno, tmp_path
    return invoca


def _papeis(run_one):
    return {m.role: str(m.content) for m in run_one.modelo.mensagens[0]}


def test_run_one_sem_agent_nao_recebe_especialista(run_one):
    result = run_one("faca algo")
    assert result.exit_code == 0, result.output
    assert "resposta final" in result.output
    papeis = _papeis(run_one)
    assert papeis["user"] == "faca algo"
    assert "INSTRUCOES DO ESPECIALISTA" not in papeis["system"]
    # Agno usa function calling nativo: o protocolo JSON de texto não pode ir junto.
    assert "via function calling nativo" in papeis["system"]


def test_run_one_com_agent_usa_system_e_modelo_do_especialista(run_one):
    import yaml as _yaml

    agents_file = run_one.pasta / "agents.yaml"
    agents_file.write_text(_yaml.dump({"agents": [{
        "name": "devops-specialist", "description": "DevOps",
        "system": "Voce e um especialista DevOps.", "model": "m-especialista",
    }]}, allow_unicode=True), encoding="utf-8")
    result = run_one("configure um pipeline", "--agent", "devops-specialist", "--agents", str(agents_file))
    assert result.exit_code == 0, result.output
    papeis = _papeis(run_one)
    assert "Voce e um especialista DevOps." in papeis["system"]
    assert papeis["user"] == "configure um pipeline"
    assert run_one.modelo.specs[0]["model"] == "m-especialista"


def test_run_one_agent_desconhecido_segue_generico(run_one):
    result = run_one("tarefa", "--agent", "nao-existe", "--agents", str(run_one.pasta / "agents.yaml"))
    assert result.exit_code == 0, result.output
    assert "INSTRUCOES DO ESPECIALISTA" not in _papeis(run_one)["system"]


def test_run_one_executa_tool_e_registra_o_run_como_agno(run_one, monkeypatch):
    import json as _json

    from agno.models.response import ModelResponse

    from bauer import agno_runtime as kernel_mod

    criados = []
    original = kernel_mod.build_governance
    monkeypatch.setattr(kernel_mod, "build_governance", lambda *a, **k: criados.append(original(*a, **k)) or criados[-1])
    run_one.modelo.passos.insert(0, ModelResponse(role="assistant", tool_calls=[{
        "id": "c1", "type": "function",
        "function": {"name": "write_file", "arguments": _json.dumps({"path": "ola.txt", "content": "oi"})}}]))
    result = run_one("crie ola.txt")
    assert result.exit_code == 0, result.output
    assert (run_one.pasta / "ola.txt").read_text(encoding="utf-8") == "oi"
    run = criados[0].runs.list_runs()[0]
    assert (run.status, run.runtime_adapter, run.tool_calls_count) == ("completed", "agno", 1)


def test_run_one_falha_do_modelo_sai_com_codigo_1_e_motivo(run_one):
    run_one.modelo.passos = [RuntimeError("provider caiu")]
    result = run_one("tarefa")
    assert result.exit_code == 1
    assert "provider caiu" in result.output


# ─── _resolve_cwd_project (detecção/adoção da pasta atual como workspace) ─────


class TestResolveCwdProject:
    """A cola de CLI: detecção automática + adoção com uma confirmação."""

    def _isolate(self, monkeypatch, tmp_path):
        reg = tmp_path / "projects.json"
        monkeypatch.setattr("bauer.projects_registry._DEFAULT_REGISTRY", reg)
        return reg

    def test_registered_dir_auto_used_without_prompt(self, monkeypatch, tmp_path):
        import bauer.commands.agent_cmd as m
        from bauer import projects_registry as pr

        self._isolate(monkeypatch, tmp_path)
        proj = tmp_path / "meu-projeto"
        proj.mkdir()
        pr.add_project(proj)

        # confirm NUNCA deve ser chamado para pasta já registrada
        def _boom(*a, **k):
            raise AssertionError("não deveria pedir confirmação")
        monkeypatch.setattr(m.typer, "confirm", _boom)

        got = m._resolve_cwd_project(interactive=True, cwd=proj)
        assert got is not None
        assert got.resolve() == proj.resolve()

    def test_new_folder_adopted_on_yes(self, monkeypatch, tmp_path):
        import bauer.commands.agent_cmd as m
        from bauer import projects_registry as pr

        self._isolate(monkeypatch, tmp_path)
        proj = tmp_path / "novo-vazio"
        proj.mkdir()  # pasta VAZIA — o fluxo do usuário

        monkeypatch.setattr(m.typer, "confirm", lambda *a, **k: True)
        got = m._resolve_cwd_project(interactive=True, cwd=proj)

        assert got is not None and got.resolve() == proj.resolve()
        # adoção registrou o projeto (aparece na tela Projetos)
        assert pr.find_project_for_cwd(proj) is not None

    def test_new_folder_declined_keeps_default(self, monkeypatch, tmp_path):
        import bauer.commands.agent_cmd as m
        from bauer import projects_registry as pr

        self._isolate(monkeypatch, tmp_path)
        proj = tmp_path / "recusado"
        proj.mkdir()

        monkeypatch.setattr(m.typer, "confirm", lambda *a, **k: False)
        got = m._resolve_cwd_project(interactive=True, cwd=proj)

        assert got is None
        assert pr.find_project_for_cwd(proj) is None  # não registrou

    def test_non_interactive_never_adopts(self, monkeypatch, tmp_path):
        import bauer.commands.agent_cmd as m
        from bauer import projects_registry as pr

        self._isolate(monkeypatch, tmp_path)
        proj = tmp_path / "sem-tty"
        proj.mkdir()

        def _boom(*a, **k):
            raise AssertionError("não deveria perguntar sem TTY")
        monkeypatch.setattr(m.typer, "confirm", _boom)

        got = m._resolve_cwd_project(interactive=False, cwd=proj)
        assert got is None
        assert pr.find_project_for_cwd(proj) is None

    def test_sensitive_dir_never_adopts(self, monkeypatch, tmp_path):
        import bauer.commands.agent_cmd as m

        self._isolate(monkeypatch, tmp_path)

        def _boom(*a, **k):
            raise AssertionError("não deveria perguntar em pasta sensível")
        monkeypatch.setattr(m.typer, "confirm", _boom)

        got = m._resolve_cwd_project(interactive=True, cwd=Path.home())
        assert got is None
