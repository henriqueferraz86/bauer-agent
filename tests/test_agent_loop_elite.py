"""Testes da Fase 2 — agent loop elite.

2.1 Native tool calling com downgrade automático para bridge
2.3 Syntax check pós write_file/patch
2.4 Reflection forçada a cada N tool calls
2.5 Compressão prefere auxiliary model
"""

from __future__ import annotations



# ─── 2.1 Downgrade native → bridge ─────────────────────────────────────────────

# ─── 2.3 Syntax check pós-write ────────────────────────────────────────────────

class TestPostWriteSyntaxCheck:
    def _router(self, tmp_path):
        from bauer.tool_router import ToolRouter
        return ToolRouter(workspace=tmp_path)

    def test_python_invalido_gera_aviso(self, tmp_path):
        router = self._router(tmp_path)
        result = router.execute({
            "action": "write_file",
            "args": {"path": "broken.py", "content": "def f(:\n    pass"},
        })
        assert "syntax" in result.lower() or "sintaxe" in result.lower()

    def test_python_valido_sem_aviso(self, tmp_path):
        router = self._router(tmp_path)
        result = router.execute({
            "action": "write_file",
            "args": {"path": "ok.py", "content": "def f():\n    return 1\n"},
        })
        assert "erro" not in result.lower()

    def test_json_invalido_gera_aviso(self, tmp_path):
        router = self._router(tmp_path)
        result = router.execute({
            "action": "write_file",
            "args": {"path": "broken.json", "content": '{"a": 1,}'},
        })
        assert "syntax" in result.lower() or "sintaxe" in result.lower() or "json" in result.lower()

    def test_yaml_invalido_gera_aviso(self, tmp_path):
        router = self._router(tmp_path)
        result = router.execute({
            "action": "write_file",
            "args": {"path": "broken.yaml", "content": "a: [1, 2\nb: }{"},
        })
        assert "syntax" in result.lower() or "sintaxe" in result.lower() or "yaml" in result.lower()

    def test_arquivo_txt_nao_e_checado(self, tmp_path):
        router = self._router(tmp_path)
        result = router.execute({
            "action": "write_file",
            "args": {"path": "nota.txt", "content": "def f(: isso nao e python"},
        })
        assert "sintaxe" not in result.lower()


# ─── 2.4 Reflection forçada ────────────────────────────────────────────────────

# ─── 2.5 Compressão aux-first ──────────────────────────────────────────────────

class TestCompressaoAuxFirst:
    def test_auxiliary_tem_prioridade_sobre_principal(self, monkeypatch):
        """Quando o auxiliary client está configurado, a compressão usa ele —
        não o modelo principal da sessão (que é caro/lento)."""
        from bauer.context_manager import ContextManager

        class MarkClient:
            def __init__(self, mark):
                self.mark = mark
                self.used = False

            def chat_stream(self, model, messages):
                self.used = True
                yield f"resumo via {self.mark}"

        principal = MarkClient("principal")
        auxiliar = MarkClient("auxiliar")

        import bauer.auxiliary_client as aux_mod
        monkeypatch.setattr(
            aux_mod, "get_compression_client", lambda: (auxiliar, "aux-model")
        )

        ctx = ContextManager(applied_context=8192)
        ctx.set_llm(principal, "main-model")
        for _ in range(30):
            ctx.messages.append({"role": "user", "content": "x" * 500})

        assert ctx.force_compress() is True
        assert auxiliar.used is True
        assert principal.used is False
        assert any("via auxiliar" in str(m.get("content", "")) for m in ctx.messages)

    def test_fallback_para_principal_sem_auxiliary(self, monkeypatch):
        from bauer.context_manager import ContextManager

        class MarkClient:
            def __init__(self):
                self.used = False

            def chat_stream(self, model, messages):
                self.used = True
                yield "resumo via principal"

        principal = MarkClient()
        import bauer.auxiliary_client as aux_mod
        monkeypatch.setattr(aux_mod, "get_compression_client", lambda: (None, None))

        ctx = ContextManager(applied_context=8192)
        ctx.set_llm(principal, "main-model")
        for _ in range(30):
            ctx.messages.append({"role": "user", "content": "y" * 500})

        assert ctx.force_compress() is True
        assert principal.used is True
