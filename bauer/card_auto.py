"""Modo automático do quadro: o que está ligado em cada projeto, os limites e o uso do dia.

Fica fora da pasta do projeto, para que um agente trabalhando nela não mude o próprio limite.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .card_edit import CardBusy
from .config_admin import _atomic_write_text

logger = logging.getLogger("bauer.card_auto")

DEFAULT_CARDS, DEFAULT_USD = 10, 2.0
MAX_CARDS, MAX_USD = 50, 20.0
MAX_FAILURES = 3
_CENT = 0.01
_NEW: dict[str, Any] = {"on": False, "max_cards": DEFAULT_CARDS, "max_usd": DEFAULT_USD, "off_reason": "",
                        "day": "", "cards": 0, "usd": 0.0, "reserved": 0.0, "failures": 0}


def _today() -> str:
    from .scheduled_tasks import default_timezone

    return datetime.now(ZoneInfo(default_timezone())).date().isoformat()


class AutoMode:
    def __init__(self, path: Callable[[], Path], today: Callable[[], str] = _today) -> None:
        self._path, self._today = path, today
        self._lock = threading.RLock()

    def view(self, workspace: str) -> dict[str, Any]:
        with self._lock:
            state = self._get(self._read(), workspace)
            return {**{key: state[key] for key in ("on", "max_cards", "max_usd", "off_reason", "cards")},
                    "usd": round(state["usd"], 4)}

    def enabled(self) -> list[str]:
        with self._lock:
            return [workspace for workspace, state in self._read().items() if state.get("on")]

    def set(self, workspace: str, *, on: bool, max_cards: int, max_usd: float) -> None:
        if not 1 <= max_cards <= MAX_CARDS or not 0.1 <= max_usd <= MAX_USD:
            raise ValueError(f"Use de 1 a {MAX_CARDS} cards e de US$ 0,10 a US$ {MAX_USD:.0f} por dia.")
        with self._lock:
            data = self._read()
            state = self._get(data, workspace)
            state.update(max_cards=max_cards, max_usd=max_usd)
            if on and (reason := _reached(state)):
                raise CardBusy(f"{reason} Aumente o limite ou ligue amanhã.")
            state.update(on=on, off_reason="", **({"failures": 0} if on and not state["on"] else {}))
            self._write(data)

    def start(self, workspace: str, card_usd: float) -> float | None:
        """Conta mais um card e reserva o gasto dele; ``None`` se não pode começar."""
        with self._lock:
            data = self._read()
            state = self._get(data, workspace)
            if not state["on"]:
                return None
            if reason := _reached(state):
                state.update(on=False, off_reason=reason)
                self._write(data)
                return None
            state["cards"] += 1
            state["reserved"] = min(card_usd, state["max_usd"] - state["usd"])
            self._write(data)
            return state["reserved"]

    def cancel(self, workspace: str) -> None:
        """O card não chegou a começar."""
        with self._lock:
            data = self._read()
            state = self._get(data, workspace)
            state.update(cards=max(0, state["cards"] - 1), reserved=0.0)
            self._write(data)

    def finish(self, workspace: str, usd: float, *, failed: bool) -> None:
        with self._lock:
            data = self._read()
            state = self._get(data, workspace)
            state.update(usd=state["usd"] + usd, reserved=0.0, failures=state["failures"] + 1 if failed else 0)
            reason = f"{MAX_FAILURES} cards seguidos falharam." if state["failures"] >= MAX_FAILURES else _reached(state)
            if state["on"] and reason:
                state.update(on=False, off_reason=reason)
            self._write(data)

    def recover(self, workspace: str) -> None:
        """Depois de um reinício não dá para saber quanto o card cortado gastou: conta a reserva inteira."""
        with self._lock:
            data = self._read()
            state = self._get(data, workspace)
            if state["reserved"]:
                state.update(usd=state["usd"] + state["reserved"], reserved=0.0)
                self._write(data)

    def _get(self, data: dict[str, Any], workspace: str) -> dict[str, Any]:
        state = data[workspace] = {**_NEW, **data.get(workspace, {})}
        if state["day"] != self._today():
            state.update(day=self._today(), cards=0, usd=0.0)
        return state

    def _read(self) -> dict[str, Any]:
        """Arquivo ilegível vale como tudo desligado."""
        try:
            data = json.loads(self._path().read_text(encoding="utf-8"))
            return {key: value for key, value in data.items() if isinstance(value, dict)}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError) as exc:
            logger.warning("auto mode state unreadable: %s", type(exc).__name__)
            return {}

    def _write(self, data: dict[str, Any]) -> None:
        self._path().parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(self._path(), json.dumps(data, ensure_ascii=False, indent=2))


def _reached(state: dict[str, Any]) -> str:
    if state["cards"] >= state["max_cards"]:
        return f"O limite de {state['max_cards']} cards por dia foi atingido."
    if state["max_usd"] - state["usd"] < _CENT:
        return f"O limite de US$ {state['max_usd']:.2f} por dia foi atingido.".replace(".", ",", 1)
    return ""
