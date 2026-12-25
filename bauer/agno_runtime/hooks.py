"""Hooks de governança do Agno que falham fechados (ADR 002, condição 1).

O Agno só interrompe o run com ``InputCheckError`` ou ``OutputCheckError``.
Qualquer outra exceção de um hook é apenas logada e o modelo é chamado, ou o run
termina ``COMPLETED``. Por isso todo hook passa por aqui.
"""

from __future__ import annotations

from functools import wraps
from pathlib import Path
from weakref import WeakSet
from typing import Any, Callable

#: motivo com que o adaptador reconhece o kill-switch e devolve ``cancelled``
KILL_SWITCH = "kill_switch: runtime kill switch ativo"


def fail_closed(hook: Callable[..., Any], *, saida: bool = False) -> Callable[..., Any]:
    """Converte qualquer falha do hook na exceção que o Agno respeita."""
    from agno.exceptions import CheckTrigger, InputCheckError, OutputCheckError

    @wraps(hook)
    def protegido(*args: Any, **kwargs: Any) -> Any:
        try:
            return hook(*args, **kwargs)
        except (InputCheckError, OutputCheckError):
            raise
        except Exception as exc:
            motivo = f"governança falhou em {getattr(hook, '__name__', 'hook')}: {type(exc).__name__}: {exc}"
            if saida:
                raise OutputCheckError(motivo, check_trigger=CheckTrigger.OUTPUT_NOT_ALLOWED) from exc
            raise InputCheckError(motivo, check_trigger=CheckTrigger.INPUT_NOT_ALLOWED) from exc

    protegido.bauer_fail_closed = True  # type: ignore[attr-defined]
    return protegido


_KILL_SWITCHES: WeakSet[Any] = WeakSet()


def pre_hooks(runtime_root: str | Path | None) -> list[Any]:
    """Kill-switch antes de cada ``Agent.run``, também para quem chama fora do laço.

    Policy e orçamento ficam na admissão (``Governance``): avaliá-los aqui
    reservaria orçamento e pediria aprovação de novo a cada rodada.
    """
    if runtime_root is None:
        return []

    def kill_switch() -> None:
        from agno.exceptions import CheckTrigger, InputCheckError

        from ..core.runtime.resilience import RuntimeControl

        if RuntimeControl(root=runtime_root).kill_switch_enabled():
            raise InputCheckError(KILL_SWITCH, check_trigger=CheckTrigger.INPUT_NOT_ALLOWED)

    hook = fail_closed(kill_switch)
    _KILL_SWITCHES.add(hook)
    return [hook]


def is_kill_switch(hook: Any) -> bool:
    """Verdadeiro só para um hook criado por ``pre_hooks``."""
    return callable(hook) and hook in _KILL_SWITCHES


def post_hooks(*hooks: Callable[..., Any]) -> list[Any]:
    return [fail_closed(hook, saida=True) for hook in hooks]
