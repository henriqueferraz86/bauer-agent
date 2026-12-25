"""Ligação do streaming no turno interativo (plano 028 F1).

Os módulos isolados já têm teste. O que quebra em silêncio é a LIGAÇÃO: o
turno esquecer de passar `on_delta`, ou o fim do turno reimprimir o que já
apareceu ao vivo (resposta em dobro na tela).
"""

from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

from rich.console import Console

from bauer.agent import _ja_exibido, _make_streamer
from bauer.ui_stream import ConsoleStreamRenderer


def _console() -> Console:
    return Console(file=io.StringIO(), force_terminal=False, width=100)


def _ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.get_payload.return_value = []
    ctx.messages = []
    return ctx


class TestNaoImprimirDuasVezes:
    def test_json_de_tool_nao_aparece_durante_streaming(self):
        con = _console()
        s = ConsoleStreamRenderer(con)
        s.on_delta('{"command":"docker ps -q"}')
        s.close()

        assert '{"command"' not in con.file.getvalue()
        assert s.escreveu_algo is False

    def test_texto_ja_transmitido_nao_reimprime(self):
        con = _console()
        s = ConsoleStreamRenderer(con)
        s.on_delta("a resposta completa")
        s.close()
        assert _ja_exibido(s, "a resposta completa") is True

    def test_espaco_em_volta_nao_conta(self):
        con = _console()
        s = ConsoleStreamRenderer(con)
        s.on_delta("resposta\n\n")
        s.close()
        assert _ja_exibido(s, "  resposta  ") is True

    def test_texto_diferente_do_transmitido_imprime(self):
        """Gate de qualidade/replan pode trocar o texto final — aí a tela
        precisa mostrar o que valeu, não o que foi descartado."""
        con = _console()
        s = ConsoleStreamRenderer(con)
        s.on_delta("rascunho reprovado")
        s.close()
        assert _ja_exibido(s, "resposta corrigida") is False

    def test_sem_streamer_sempre_imprime(self):
        assert _ja_exibido(None, "qualquer coisa") is False

    def test_streamer_que_nao_escreveu_nada(self):
        assert _ja_exibido(ConsoleStreamRenderer(_console()), "texto") is False


class TestQuandoLigar:
    def test_desligado_sem_tty(self):
        """Sem terminal (pipe, CI) não há o que animar, e sequência de cursor
        no meio de um arquivo é lixo."""
        with patch("sys.stdin") as stdin:
            stdin.isatty.return_value = False
            assert _make_streamer(_console()) is None

    def test_ligado_em_tty(self):
        with patch("sys.stdin") as stdin:
            stdin.isatty.return_value = True
            assert isinstance(_make_streamer(_console()), ConsoleStreamRenderer)

    def test_config_pode_desligar(self):
        cfg = MagicMock()
        cfg.agent.stream_response = False
        with patch("sys.stdin") as stdin, patch("bauer.config_loader.load_config", return_value=cfg):
            stdin.isatty.return_value = True
            assert _make_streamer(_console()) is None

    def test_config_ilegivel_mantem_o_padrao(self):
        with patch("sys.stdin") as stdin, \
             patch("bauer.config_loader.load_config", side_effect=RuntimeError("config quebrado")):
            stdin.isatty.return_value = True
            assert isinstance(_make_streamer(_console()), ConsoleStreamRenderer)
