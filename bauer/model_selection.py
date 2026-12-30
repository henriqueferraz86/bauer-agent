"""Modelo escolhido no painel: o do chat, o "automático" e o de cada agente.

``serve-model-state.json`` guarda o modelo do chat e se o automático (troca por
complexidade) está ligado; ``agent-models.json`` guarda a escolha por agente.
Agente sem escolha própria segue o chat, e não o padrão do ``config.yaml``.
"""

from __future__ import annotations

import json
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

STATE_FILE = "serve-model-state.json"
AGENTS_FILE = "agent-models.json"
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_KEY_ENV = {"openai": "OPENAI_API_KEY"}


@dataclass(frozen=True)
class TurnModel:
    """Modelo do turno em andamento, para a tarefa delegada seguir o chat."""

    client: Any
    model: str
    for_agent: Callable[[str], "tuple[Any, str] | None"] = lambda _agent_id: None


TURN_MODEL: ContextVar[TurnModel | None] = ContextVar("bauer_turn_model", default=None)


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _pair(item: Any) -> tuple[str, str] | None:
    if not isinstance(item, dict):
        return None
    provider, model = str(item.get("provider") or "").strip().lower(), str(item.get("model") or "").strip()
    return (provider, model) if provider and model else None


def chat_selection(root: str | Path) -> tuple[str, str] | None:
    return _pair(_read(Path(root) / STATE_FILE))


def chat_auto(root: str | Path) -> bool | None:
    """``None`` quando ninguém escolheu: vale o ``router_enabled`` do config."""
    value = _read(Path(root) / STATE_FILE).get("auto")
    return value if isinstance(value, bool) else None


def save_chat_selection(root: str | Path, provider: str, model: str, *, auto: bool | None) -> None:
    data: dict[str, Any] = {"provider": provider, "model": model}
    if auto is not None:
        data["auto"] = auto
    _write(Path(root) / STATE_FILE, data)


def agent_models(root: str | Path) -> dict[str, tuple[str, str]]:
    return {str(key): pair for key, item in _read(Path(root) / AGENTS_FILE).items()
            if (pair := _pair(item)) is not None}


def set_agent_model(root: str | Path, agent_id: str, provider: str, model: str) -> None:
    """Grava a escolha do agente; provider e modelo vazios voltam ao automático."""
    provider, model = provider.strip().lower(), model.strip()
    if bool(provider) != bool(model):
        raise ValueError("Informe o provider e o modelo, ou nenhum dos dois.")
    if provider and (not _SLUG.fullmatch(provider) or len(model) > 200 or not model.isprintable()):
        raise ValueError("Provider ou modelo inválido.")
    data = {key: {"provider": pair[0], "model": pair[1]} for key, pair in agent_models(root).items()}
    data.pop(agent_id, None)
    if provider:
        data[agent_id] = {"provider": provider, "model": model}
    _write(Path(root) / AGENTS_FILE, data)


def selection_for_agent(root: str | Path | None, agent_id: str, config: Any = None) -> tuple[str, str] | None:
    """Escolha do agente ou, sem ela, a do chat. Sob ``--local``, só o que roda aqui."""
    if root is None:
        return None
    from .model_router import local_only_active, provider_e_local

    for pair in (agent_models(root).get(agent_id), chat_selection(root)):
        if pair and (not local_only_active() or provider_e_local(pair[0], config)):
            return pair
    return None


def credential_missing(provider: str, config: Any) -> bool:
    """``True`` só quando se sabe que o provider exige chave ou login e não há nenhum."""
    from .onboarding import _KEY_ENV as known

    variable = {**known, **_KEY_ENV}.get(provider)
    if not variable or os.environ.get(variable) or getattr(getattr(config, provider, None), "api_key", ""):
        return False
    try:
        from .auth import AuthManager

        return AuthManager().store.load(provider) is None
    except Exception:  # noqa: BLE001 - na dúvida, não barra a troca
        return False


def failure_reason(exc: BaseException, provider: str, model: str) -> str:
    """Motivo público de um turno que falhou, sem repetir o texto do provider."""
    from .error_classifier import FailReason, classify_api_error

    target = f"{provider} / {model}"
    if isinstance(exc, Exception):
        reason = classify_api_error(exc).reason
        if reason in {FailReason.AUTH_ERROR, FailReason.AUTH_PERMANENT}:
            return f"{target} recusou a credencial. Confira o login ou a chave desse provedor em Configurações."
        if reason in {FailReason.QUOTA_EXCEEDED, FailReason.RATE_LIMIT}:
            return f"{target} chegou ao limite de uso. Tente mais tarde ou escolha outro modelo."
        if reason is FailReason.MODEL_NOT_FOUND:
            return f"{target} não está disponível nesta conta. Escolha outro modelo."
    return "consulte os logs sanitizados e tente novamente."
