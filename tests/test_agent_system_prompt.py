"""O system prompt nunca ensina a escrever tool call como texto (plans/023)."""

from __future__ import annotations


class _FakeRouter:
    def available_tools(self):
        return ["write_file", "run_command", "list_dir", "web_search"]

    def tool_info(self, name):
        return {"args": ["path"], "description": f"tool {name}"}


def _prompt():
    from bauer.agent import _build_system_prompt

    return _build_system_prompt(_FakeRouter())


def test_prompt_nao_ensina_tool_call_como_texto():
    p = _prompt()
    assert "responda SOMENTE com o JSON" not in p
    assert '{"action"' not in p
    assert "function calling nativo" in p
    assert "write_file" in p and "run_command" in p and "list_dir" in p


def test_prompt_describes_linux_with_unix_constraints(monkeypatch):
    import bauer.agent as agent

    monkeypatch.setattr(agent.platform, "system", lambda: "Linux")
    prompt = _prompt()

    assert "roda em **Windows**" not in prompt
    assert "roda em **Linux** (Unix)" in prompt
    assert "`/tmp/...` ou `/home/...`" in prompt
    assert "NAO use: `ls` (use tool list_dir)" in prompt


def test_prompt_keeps_windows_constraints(monkeypatch):
    import bauer.agent as agent

    monkeypatch.setattr(agent.platform, "system", lambda: "Windows")
    prompt = _prompt()

    assert "Voce roda em **Windows** com Python no venv. Subprocess usa `shell=False`." in prompt
    assert "`C:/...` ou `/Users/...`" in prompt
    assert "NAO use: `dir` (use tool list_dir)" in prompt


def test_prompt_reflects_terminal_availability_and_approval_precedence(tmp_path):
    from bauer.agent import _build_system_prompt
    from bauer.tool_router import ToolRouter

    enabled = _prompt()
    assert "aguarde a confirmacao do usuario" in enabled
    assert "prevalece sobre as regras de autonomia" in enabled
    disabled = _build_system_prompt(ToolRouter(workspace=tmp_path))
    assert "TERMINAL INDISPONIVEL NESTA CONFIGURACAO" in disabled
    assert "Voce tem acesso real ao terminal" not in disabled
    assert "tools.shell_enabled" in disabled
