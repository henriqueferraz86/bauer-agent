"""Endpoint validation limits for ``bauer serve`` request bodies.

These tests exercise FastAPI's 422 response at the HTTP boundary. They cover
Pydantic validation limits only. The raw byte limit, applied before any parser,
lives in ``bauer/server_body_limit.py`` (WEB-10) and is tested in
``test_server_body_limit_asgi.py``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

fastapi = pytest.importorskip("fastapi", reason="FastAPI nao instalado")
from fastapi.testclient import TestClient  # noqa: E402

from bauer.server import create_app  # noqa: E402

pytestmark = pytest.mark.usefixtures("modelo_do_cliente")


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    """App hermetic with both execution paths replaced by fixed responses."""
    from bauer.tool_router import ToolRouter

    model_client = MagicMock()
    model_client.chat_stream.return_value = iter(["ok"])
    model_client.list_models.return_value = ["test-model"]
    model_client.has_model.return_value = True
    with (
        patch("bauer.core.runtime.agno_turn.run_agno_round", return_value=("ok", [])),
        patch("bauer.core.runtime.agno_turn.run_agno_round", return_value=("ok", [])),
    ):
        app = create_app(
            model_name="test-model",
            applied_context=4096,
            router=ToolRouter(workspace=tmp_path),
            client=model_client,
            system_prompt="test",
            sessions_dir=tmp_path / "sessions",
            api_key="",
            rate_limit_requests=0,
        )
    return TestClient(app, raise_server_exceptions=True)


def test_chat_rejects_message_above_limit(client: TestClient):
    response = client.post("/chat", json={"message": "x" * 100_001})
    assert response.status_code == 422


def test_chat_accepts_message_at_limit(client: TestClient):
    response = client.post("/chat", json={"message": "x" * 100_000})
    assert response.status_code == 200


def test_oai_rejects_empty_messages(client: TestClient):
    response = client.post("/v1/chat/completions", json={"messages": []})
    assert response.status_code == 422


def test_oai_rejects_too_many_messages(client: TestClient):
    messages = [{"role": "user", "content": "ok"}] * 201
    response = client.post("/v1/chat/completions", json={"messages": messages})
    assert response.status_code == 422


def test_oai_rejects_content_above_limit(client: TestClient):
    response = client.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "x" * 200_001}],
    })
    assert response.status_code == 422


def test_oai_accepts_content_at_limit(client: TestClient):
    response = client.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "x" * 200_000}],
    })
    assert response.status_code == 200
