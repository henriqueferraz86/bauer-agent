"""E2E smoke com provider REAL — o teste que os 3.000 mocks não substituem.

Roda contra o opencode free tier (sem API key). Desabilitado por padrão;
ativa com a env var BAUER_E2E_REAL=1::

    BAUER_E2E_REAL=1 pytest tests/test_e2e_smoke_real.py -v

Por que existe: em 2026-06-10, 8 bugs de wiring chegaram ao usuário com a
suite inteira verde — todos invisíveis para testes com mock (think field
ignorado, contexto cloud travado em 4096, compressão inalcançável...).
Este smoke exercita o caminho de produção: client real → payload real →
resposta real.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("BAUER_E2E_REAL") != "1",
    reason="E2E real desabilitado (set BAUER_E2E_REAL=1 para rodar)",
)

OPENCODE_HOST = "https://opencode.ai/zen"


@pytest.fixture(scope="module")
def modelo() -> str:
    """Primeiro modelo oferecido pelo Bauer que o provedor aceita agora.

    Nome que saiu do catálogo é defeito nosso e falha. Cota gratuita esgotada ou
    modelo fora do ar é do provedor: pula, dizendo o motivo.
    """
    from bauer.model_switcher import OPENCODE_MODELS
    from bauer.openai_client import OpenAIClientError

    client = _make_client()
    oferecidos = [nome for nome, _ in OPENCODE_MODELS]
    fora = sorted(set(oferecidos) - set(client.list_models()))
    assert not fora, f"modelos que o provedor não lista mais: {fora}"
    recusas = []
    for nome in oferecidos:
        try:
            if "".join(client.chat_stream(nome, [{"role": "user", "content": "Responda apenas: OK"}])).strip():
                return nome
            recusas.append(f"{nome}: resposta vazia")
        except OpenAIClientError as exc:
            texto = str(exc)
            if "Model is unavailable" in texto:
                recusas.append(f"{nome}: fora do ar")
            elif "429" in texto or "FreeUsageLimit" in texto:
                recusas.append(f"{nome}: cota gratuita esgotada")
            else:
                raise
    if all("resposta vazia" in r for r in recusas):
        pytest.fail("todos os modelos responderam vazio")
    pytest.skip("provedor gratuito indisponível — " + " | ".join(recusas))


def _make_client():
    from bauer.openai_client import OpenAIClient
    return OpenAIClient(
        host=OPENCODE_HOST,
        api_key="public",
        timeout_seconds=60,
    )


class TestSmokeOpencode:
    def test_chat_simples_responde(self, modelo):
        client = _make_client()
        parts = list(client.chat_stream(
            modelo,
            [{"role": "user", "content": "Responda apenas: OK"}],
        ))
        response = "".join(parts)
        assert response.strip(), "provider real retornou resposta vazia"

    def test_multi_turn_nao_retorna_vazio(self, modelo):
        """Regressão do bug gemma4: 2º turno retornava vazio."""
        client = _make_client()
        messages = [{"role": "user", "content": "Diga 'um'"}]
        r1 = "".join(client.chat_stream(modelo, messages))
        assert r1.strip()
        messages += [
            {"role": "assistant", "content": r1},
            {"role": "user", "content": "Agora diga 'dois'"},
        ]
        r2 = "".join(client.chat_stream(modelo, messages))
        assert r2.strip(), "segundo turno retornou vazio (bug classe gemma4)"

    def test_compressao_forcada_e_retry(self, modelo):
        """force_compress num histórico real seguido de chamada real."""
        from bauer.context_manager import ContextManager

        from bauer.context_manager import TAIL_BUDGET_TOKENS

        client = _make_client()
        ctx = ContextManager(applied_context=65536, provider="opencode")
        # Enche o histórico com lixo comprimível.
        #
        # O volume tem que passar do TAIL_BUDGET_TOKENS: `force_compress` separa
        # a cauda recente (que ela preserva) do resto (que ela resume), e se
        # TUDO couber na cauda não há o que comprimir — `False` é a resposta
        # correta, não um bug. O teste montava 30 pares (~3.9k tokens) contra
        # um tail budget de 8192, então falhava por premissa envelhecida, não
        # por regressão. Deriva do valor real para não envelhecer de novo.
        alvo_tokens = TAIL_BUDGET_TOKENS * 3
        i = 0
        while ctx.used_tokens < alvo_tokens:
            ctx.messages.append({"role": "user", "content": f"dado {i}: " + "x" * 500})
            ctx.messages.append({"role": "assistant", "content": f"anotado {i}"})
            i += 1
        before = ctx.used_tokens
        assert before > TAIL_BUDGET_TOKENS, "histórico não excedeu a cauda; nada a comprimir"
        compressed = ctx.force_compress()
        assert compressed
        assert ctx.used_tokens < before
        # Pós-compressão o modelo ainda responde
        ctx.add_user("Responda apenas: FIM")
        parts = list(client.chat_stream(modelo, ctx.get_payload()))
        assert "".join(parts).strip()
