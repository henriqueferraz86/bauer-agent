"""Sprint 109 — catálogo enxuto e Finanças só leitura, sem rede."""

from __future__ import annotations

import json
import sys
import types
from types import SimpleNamespace

import pytest

pytest.importorskip("agno")

from bauer.core.runtime.agno_capabilities import catalog
from bauer.core.runtime.agno_capabilities.catalog import CapabilityError, catalog_entries, resolve_capability
from bauer.core.runtime.agno_catalog import AgnoCapabilityCatalog
from bauer.core.runtime.agno_turn import _FINANCAS, _ferramentas
from bauer.tool_router import ToolRouter
from bauer.tools.base import ToolError

KEPT = {
    "agno.spider", "agno.firecrawl", "agno.brightdata", "agno.oxylabs", "agno.scrapegraph", "agno.e2b", "agno.daytona",
    "agno.superserve", "agno.google.bigquery", "agno.redshift", "agno.neo4j", "agno.docling", "agno.moviepy_video",
    "agno.aws_ses", "agno.aws_lambda",
}


@pytest.fixture()
def yahoo(monkeypatch, tmp_path):
    """Pacote ``yfinance`` falso: registra o que sairia para a rede."""
    asked: list[str] = []

    class Ticker:
        def __init__(self, symbol, session=None):
            asked.append(symbol)
            self.info = {"symbol": symbol, "currentPrice": 38.5, "regularMarketPrice": 38.5, "currency": "BRL"}
            self.fast_info = {"lastPrice": 38.5}

    class Search:
        def __init__(self, query, max_results, news_count, timeout):
            self.news = [] if query.endswith(".SA") else [
                {"title": "Manchete", "link": "https://finance.yahoo.com/n", "publisher": "Reuters",
                 "providerPublishTime": 1798634752}]

    fake = types.ModuleType("yfinance")
    fake.Ticker = Ticker
    fake.Search = Search
    fake.set_tz_cache_location = lambda path: None
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    real = catalog.module_spec_exists
    monkeypatch.setattr(catalog, "module_spec_exists", lambda name: name == "yfinance" or real(name))
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FINANCIAL_DATASETS_API_KEY", "nao-pode-ser-usada")
    return asked


def _functions(tmp_path, ref):
    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter

    (tmp_path / "ws").mkdir(exist_ok=True)
    adapter = AgnoRuntimeAdapter(adapter_config={"workspace": str(tmp_path / "ws")}, runtime_policy_root=tmp_path / "rt")
    return {fn.name: fn for fn in adapter._map_tools([ref])}


def _name(tool):
    return getattr(tool, "name", None) or tool.__name__


def test_tela_esconde_incompativeis_mas_a_recusa_continua():
    full = {row["id"]: row for row in catalog_entries()}
    shown = {row["id"] for row in AgnoCapabilityCatalog().list()}
    hidden = {cid for cid, row in full.items() if row["review"] == "incompatible"}
    assert len(hidden) == 53 and not hidden & shown
    assert set(full) - hidden <= shown
    for capability_id in hidden:
        with pytest.raises(CapabilityError):
            resolve_capability(capability_id)


def test_itens_uteis_ficam_visiveis_e_bloqueados():
    shown = {row["id"]: row for row in AgnoCapabilityCatalog().list()}
    for capability_id in KEPT:
        assert shown[capability_id]["state"] == "blocked_by_policy"
        assert "alta adaptador" in shown[capability_id]["reason"]
        with pytest.raises(CapabilityError):
            resolve_capability(capability_id)


def test_financas_usa_so_o_yahoo_e_confere_o_codigo(yahoo, tmp_path):
    functions = _functions(tmp_path, "agno.finance")
    assert len(functions) == 11
    quote = functions["agno_finance__get_quote"]
    data = json.loads(quote.entrypoint(symbol="PETR4.SA"))
    assert data["price"] == 38.5 and data["provider"] == "yfinance"
    for bad in ("../v1/x", "NVDA?x=1", "http://10.0.0.1", "", "A" * 21):
        with pytest.raises(ToolError, match="inválido"):
            quote.entrypoint(symbol=bad)
    assert yahoo == ["PETR4.SA"]


def test_noticias_vem_da_busca_do_yahoo(yahoo, tmp_path):
    news = _functions(tmp_path, "agno.finance:get_news")["agno_finance__get_news"]
    item = json.loads(news.entrypoint(symbol="nvda", limit=3))["results"][0]
    assert item["source"] == "Reuters" and item["published_at"].startswith("2026-12-30T")
    empty = json.loads(news.entrypoint(symbol="PETR4.SA"))
    assert empty["results"] == [] and "web_search" in empty["hint"]


def test_chat_recebe_financas_so_com_pacote_e_web(yahoo, tmp_path, monkeypatch):
    router = ToolRouter(workspace=tmp_path, web_enabled=True)
    assert _ferramentas(router)[-1] == _FINANCAS
    assert _ferramentas(SimpleNamespace(available_tools=lambda: ["read_file"])) == ["read_file"]
    limited = SimpleNamespace(available_tools=lambda: ["web_search"], _tool_allowlist={"web_search"})
    assert _ferramentas(limited) == ["web_search"]
    monkeypatch.setitem(sys.modules, "yfinance", None)
    assert _FINANCAS not in _ferramentas(router)


def test_turno_seguinte_nao_duplica_a_ferramenta(yahoo, tmp_path):
    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter

    router = ToolRouter(workspace=tmp_path, web_enabled=True)
    for _ in range(2):
        adapter = AgnoRuntimeAdapter(adapter_config={"workspace": str(tmp_path)}, tool_router=router,
                                     runtime_policy_root=tmp_path / "rt")
        mapped = adapter._map_tools(_ferramentas(router))
        names = [_name(fn) for fn in mapped if _name(fn).startswith("agno_finance__")]
        assert len(names) == len(set(names)) == 7
        next(fn for fn in mapped if _name(fn) == "agno_finance__get_quote").entrypoint(symbol="NVDA")
    assert yahoo == ["NVDA", "NVDA"]
