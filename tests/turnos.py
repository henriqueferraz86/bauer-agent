"""Turno falso no lugar do Agno."""

import inspect

#: Clientes falsos dos providers reserva, para ``modelo_do_cliente``.
RESERVAS: dict = {}


def como_rodada(turno):
    """``turno(ctx, router, client, model[, fallbacks])`` com a assinatura de ``run_agno_round``."""
    def rodada(cfg, router, ctx, **k):
        args = [ctx, router, k.get("chatgpt_client"), k["model"], k.get("fallbacks", [])]
        posicionais = [p for p in inspect.signature(turno).parameters.values()
                       if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        varargs = any(p.kind is p.VAR_POSITIONAL for p in inspect.signature(turno).parameters.values())
        return turno(*(args if varargs else args[:len(posicionais)]))
    return rodada


def troca_turno(monkeypatch, turno):
    """``turno`` no lugar da rodada do Agno."""
    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round", como_rodada(turno))
