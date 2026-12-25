"""Turno falso que vale para os dois motores (plano 069)."""


#: Clientes falsos dos providers reserva, para ``modelo_do_cliente``.
RESERVAS: dict = {}


def troca_turno(monkeypatch, turno):
    """``turno(ctx, router, client, model, fallbacks)`` no lugar do motor.

    A linha do motor nativo sai junto com ele, na fase 6.
    """
    monkeypatch.setattr("bauer.agent.run_one_turn_with_fallback", turno)
    monkeypatch.setattr(
        "bauer.core.runtime.agno_turn.run_agno_round",
        lambda cfg, router, ctx, **k: turno(ctx, router, k.get("chatgpt_client"), k["model"], k["fallbacks"]))
