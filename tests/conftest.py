"""Hermeticidade global da suíte — nenhum teste faz chamada de LLM real.

Causa-raiz (2026-07-02): o CI foi de ~5min para 2-3.5h a partir do commit
4a7061b, que trocou o config.yaml do REPO de openai/api_key-vazia (falhava
instantâneo) para opencode (provider vivo, OAuth global). Qualquer caminho
best-effort com cfg=None — em especial a compressão semântica do
ContextManager via auxiliary_client._try_load_default_config() — passou a
carregar esse config real (cwd do pytest = raiz do repo), construir um client
de verdade e fazer chamadas HTTP reais DENTRO dos testes, com retry/backoff
de 2s/4s/8s em 429 do free tier. Resultado medido: testes de
test_context_manager*.py levando 40-75s CADA (vs <1s rule-based).

Correção nas DUAS camadas de fallback do load_config:
- BAUER_CONFIG → caminho inexistente (mata o autoload do config.yaml do cwd
  no auxiliary_client);
- BAUER_HOME → diretório temporário vazio (mata o fallback para
  ~/.bauer/config.yaml, que em máquina de dev tem provider real configurado —
  ver test_auxiliary_client.py::test_no_config_no_autoload_returns_none_pair,
  que já documentava essa armadilha por-teste).

Com isso, caminhos cfg=None degradam para (None, None) → fallback rule-based
determinístico, igual ao comportamento em CI limpo. Testes que querem exercitar
a resolução de config passam `cfg` explícito (não são afetados) ou setam os
env vars por conta própria via monkeypatch (override por-teste continua
funcionando normalmente).

os.environ é herdado por subprocessos (testes que spawnam `python -m
bauer.cli`), então a hermeticidade cobre também os testes de CLI.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

import pytest

# Módulo-level (não fixture): precisa valer antes de qualquer import/teste,
# e cada worker do pytest-xdist importa este conftest — isolamento por worker.
os.environ["BAUER_CONFIG"] = str(
    Path(tempfile.gettempdir()) / "bauer-tests-no-such-config" / "config.yaml"
)
os.environ["BAUER_HOME"] = tempfile.mkdtemp(prefix="bauer-tests-home-")
# Mesma hermeticidade para delegate_task: sem isto, testes rodando com
# cwd=raiz do repo leriam o agents.yaml REAL do projeto (agents especialistas
# reais poderiam dar match acidental em tasks de teste genéricas como
# "Calcule 2+2").
os.environ["BAUER_AGENTS_FILE"] = str(
    Path(tempfile.gettempdir()) / "bauer-tests-no-such-agents" / "agents.yaml"
)
# A suíte não tem operador humano. Pedidos não resolvidos devem expirar em
# tempo finito; testes de aprovação interativa definem seus próprios prazos.
# O serviço real mantém o prazo de produção de uma hora.
os.environ.setdefault("BAUER_APPROVAL_WAIT_SECONDS", "2")
# Agno (Agent/Team/Workflow/Eval) envia telemetria anônima para a API da Agno
# por padrão. A suíte não fala com rede: desligado para todo objeto Agno.
os.environ["AGNO_TELEMETRY"] = "false"
# Modelo de eco do adaptador Agno: em produção, modelo não configurado é erro.
os.environ["BAUER_AGNO_OFFLINE_MODEL"] = "1"

# Mesma hermeticidade para MCP: `MCP_SERVER_<NOME>` no ambiente VENCE o
# config.yaml na descoberta de servidores, então um dev com MCP configurado
# via env via servidores a mais do que o teste montou.
# test_mcp_discovery::test_lista_servidores_do_config falhava só na máquina do
# dev ("3 servidor(es)" em vez de 2, por causa de MCP_SERVER_GITMCP) e passava
# no CI — parecia flake de plataforma, era ambiente vazando para dentro do teste.
for _k in [k for k in os.environ if k.startswith("MCP_SERVER_")]:
    del os.environ[_k]
# Mesma hermeticidade para embeddings: com Ollama acessível, o EmbeddingEngine
# troca o TF-IDF esparso por embedding denso — e denso dá similaridade NÃO-NULA
# para qualquer par de textos. Testes que afirmam "esta busca não acha nada"
# (test_sqlite_session_store::test_search_no_match, que procura "cobol") passam
# em CI limpo e falham na máquina de quem tem Ollama rodando. Era flake
# intermitente de aparência aleatória; é ambiente vazando para dentro do teste,
# igual ao caso do MCP_SERVER_ acima. Endereço morto = probe falha rápido.
# Quem quiser exercitar o caminho Ollama passa a URL explícita ou seta a var
# por monkeypatch (override por-teste continua funcionando).
os.environ["BAUER_OLLAMA_URL"] = "http://127.0.0.1:1"

# Mesma hermeticidade para o DIRETÓRIO ATUAL (sprint 64). Vários defaults do
# runtime são relativos ao cwd (`memory/runtime` de RunManager/ApprovalManager/
# BudgetManager/PolicyEngine, `memory/*.md` do MemoryManager, `runtime/`), e a
# suíte roda da raiz do repo: todos os testes e todos os workers xdist
# gravavam os MESMOS bancos SQLite dentro do checkout. O estado acumulava entre
# testes e entre execuções (num checkout reaproveitado, o histórico Agno fez um
# turno simples estourar o timeout), e no Windows os workers disputavam o lock
# desses arquivos. Cada teste roda com o cwd num diretório temporário do
# worker (a coleta continua na raiz: os argumentos do pytest são relativos a
# ela); o guard `_repo_root_stays_clean` abaixo falha o teste que escrever no
# checkout mesmo assim (ex.: caminho derivado de `__file__`).
REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKER_CWD = Path(tempfile.mkdtemp(prefix="bauer-tests-cwd-"))
#: Entradas que a própria ferramenta cria na raiz durante a suíte.
_ROOT_TOOL_ENTRIES = {".pytest_cache", "__pycache__", ".coverage", "coverage.xml", ".hypothesis"}


def _root_entries() -> set[str]:
    try:
        return {
            name for name in os.listdir(REPO_ROOT)
            if name not in _ROOT_TOOL_ENTRIES and not name.startswith(".coverage")
        }
    except OSError:
        return set()


@pytest.fixture(autouse=True)
def _repo_root_stays_clean(monkeypatch):
    """Roda o teste fora do checkout e falha se ele criar algo na raiz."""
    before = _root_entries()
    monkeypatch.chdir(_WORKER_CWD)
    yield
    created = _root_entries() - before
    if created:
        pytest.fail(
            "o teste criou entradas na raiz do repositório (hermeticidade, "
            f"ver tests/conftest.py): {sorted(created)}"
        )
# Mesma hermeticidade para o inventário Docker (sprint 64): todo `create_app`
# monta o router desktop, que roda `docker ps -a` no boot e grava os containers
# DO HOST no config do teste. No runner Windows o CLI do Docker existe e cada
# chamada leva segundos — centenas por suíte, em paralelo, competindo com os
# testes sensíveis a tempo. Testes do inventário passam `runner=` explícito.
os.environ["BAUER_DOCKER_DISCOVERY"] = "0"


@pytest.fixture(autouse=True)
def _close_runtime_sqlite_connections():
    """Fecha as conexões SQLite reutilizadas do runtime ao fim de cada teste.

    Desde a sprint 76 o store de runtime e o ledger de budget mantêm conexões
    abertas por processo (âncora + uma por thread). No Windows, arquivo aberto
    não pode ser apagado: sem este fechamento, o `tmp_path` de um teste ficaria
    preso pelo worker do xdist até o fim da sessão, e cada teste acumularia
    handles dos anteriores. O pool reabre sob demanda, então threads órfãs de
    um teste anterior continuam funcionando.
    """
    yield
    from bauer.core.runtime.state_store import close_all_state_stores

    close_all_state_stores()


@pytest.fixture(autouse=True)
def _isolate_kanban_board(request, monkeypatch):
    """Board kanban_db próprio por teste.

    O backend SQLite guarda tarefas num board GLOBAL sob BAUER_HOME — que este
    conftest define uma vez por sessão. Com o backend markdown isso nunca doeu
    (cada teste tinha seu tmp_path), mas ao medir/rodar com
    `agent.task_backend=sqlite` todos os testes passariam a dividir
    `boards/default/kanban.db` e o estado vazaria entre eles (testes de "lista
    vazia" quebram por tarefas criadas por OUTRO teste).

    Damos a cada teste um nome de board único. Testes que passam `board=`
    explicitamente continuam mandando — isto só troca o ponteiro default.
    """
    # md5 do nodeid: determinístico entre runs (hash() varia com
    # PYTHONHASHSEED) e sempre seguro como nome de diretório.
    digest = hashlib.md5(request.node.nodeid.encode("utf-8")).hexdigest()[:12]
    monkeypatch.setenv("BAUER_KANBAN_BOARD", f"t-{digest}")


@pytest.fixture(autouse=True)
def _isolate_local_only_mark(monkeypatch):
    """Marca `--local` (BAUER_LOCAL_ONLY, sprint 69) isolada por teste.

    `bauer agent --local`/`serve --local`/`run-one --local` gravam a marca em
    `os.environ` para os subprocessos herdarem. Num worker do xdist, um teste
    que suba esses comandos deixaria a marca para os seguintes. Registrar a
    variável aqui faz o monkeypatch restaurá-la ao fim de cada teste.
    """
    monkeypatch.setenv("BAUER_LOCAL_ONLY", "")
    # Sprint 72: o boot do `--local` também lê STT_PROVIDER/TTS_PROVIDER. Um
    # valor de nuvem no ambiente de quem roda a suíte não pode decidir teste.
    for _var in ("STT_PROVIDER", "TTS_PROVIDER", "BAUER_TTS_PROVIDER"):
        monkeypatch.delenv(_var, raising=False)


# ── Deadline anti-travamento para testes assíncronos ────────────────────────
#
# Flake real (CI do master, Windows/3.12, 2026-07-25):
# `test_start_shuts_down_when_budget_exhausted` estourou um
# `asyncio.wait_for(..., timeout=3.0)`. O watchdog que o teste espera roda a
# cada 50ms — margem de 60x — mas o job levou ~7min contra 5m44s dos anteriores:
# runner carregado. Localmente o mesmo teste passa 25/25.
#
# A lição, que vale para TODO deadline de wall-clock em teste:
#
#   O timeout aqui é REDE DE SEGURANÇA CONTRA TRAVAMENTO, não uma assertiva de
#   velocidade. No caminho feliz ele nunca é alcançado — o teste termina em
#   dezenas de ms. No caminho quebrado, ele só decide QUANTO você espera antes
#   de ver a falha. Apertá-lo não torna o código mais rápido nem o teste mais
#   rigoroso: só transforma lentidão do runner em vermelho falso.
#
# Por isso o valor é generoso. Se um teste precisa mesmo afirmar "isto é
# rápido", meça o que o código faz (iterações, chamadas) — não o relógio de
# parede de uma VM compartilhada.
DEADLINE_ANTI_TRAVAMENTO = 30.0


# ── tolerância de tempo sob execução paralela ────────────────────────────────
#
# A suíte roda com `-n auto` (pyproject). Num runner de CI carregado o worker é
# desescalonado, e asserções do tipo `elapsed < X` medem escalonamento, não o
# comportamento que pretendem verificar. Aconteceu de verdade: um deadline de
# 200ms levou 3.97s de wall clock com o mecanismo funcionando perfeitamente.
#
# Onde dá, prefira asserção DETERMINÍSTICA (um threading.Event provando que a
# chamada voltou enquanto o outro lado ainda rodava). Onde o tempo é mesmo o
# objeto do teste, multiplique o teto por este fator: ele preserva a intenção
# ("voltou MUITO antes do sleep de N s") sem transformar carga de máquina em
# falha de produto.
import os as _os

FATOR_TEMPO_CI: float = 6.0 if _os.environ.get("CI") else 3.0


@pytest.fixture
def limite():
    """Teto de tempo tolerante a escalonamento. Use com `elapsed < limite(0.2)`."""
    def _limite(segundos: float) -> float:
        return segundos * FATOR_TEMPO_CI
    return _limite


@pytest.fixture
def modelo_agno(monkeypatch):
    """Modelo Agno que segue um roteiro (``passos``); exceção no roteiro é levantada.

    ``specs`` guarda o que o adaptador pediu e ``mensagens`` o que o modelo viu.
    """
    from types import SimpleNamespace

    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter, OfflineAgnoModel

    visto = SimpleNamespace(passos=[], specs=[], mensagens=[])

    def constroi(self, spec):
        visto.specs.append(spec)
        modelo = OfflineAgnoModel(id="roteiro")

        def passo(*args, **kwargs):
            visto.mensagens.append(list(kwargs.get("messages") or args[0]))
            item = visto.passos.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        def em_stream(*args, **kwargs):
            yield passo(*args, **kwargs)

        monkeypatch.setattr(type(modelo), "invoke", lambda self, *a, **k: passo(*a, **k))
        monkeypatch.setattr(type(modelo), "invoke_stream", lambda self, *a, **k: em_stream(*a, **k))
        return modelo

    monkeypatch.setattr(AgnoRuntimeAdapter, "_build_model", constroi)
    # A espera por provider sobrecarregado continua sendo exercida, sem o relógio.
    monkeypatch.setattr("bauer.provider_retry.retry_delay_s", lambda tentativa: 0.0)
    return visto


@pytest.fixture
def modelo_do_cliente(monkeypatch):
    """O Agno conversa com o cliente falso que o teste entregou ao servidor.

    Aceita ``chat_stream`` (texto) e, em clientes de verdade, ``chat_with_tools``.
    """
    from bauer.chatgpt_backend import ChatGPTBackendClient
    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter, OfflineAgnoModel
    from tests.turnos import RESERVAS

    original = AgnoRuntimeAdapter._build_model
    RESERVAS.clear()
    monkeypatch.setattr("bauer.provider_retry.retry_delay_s", lambda tentativa: 0.0)

    def constroi(self, spec):
        if isinstance(self.chatgpt_client, ChatGPTBackendClient):
            return original(self, spec)  # tem modelo próprio no Agno
        from agno.metrics import MessageMetrics
        from agno.models.response import ModelResponse

        cliente = self.chatgpt_client or RESERVAS[spec["provider"]]
        modelo = OfflineAgnoModel(id="cliente")

        def responde(*args, **kwargs):
            mensagens = [{"role": m.role, "content": m.content} for m in kwargs.get("messages") or args[0]]
            if not callable(getattr(type(cliente), "chat_with_tools", None)):
                r = {"content": "".join(cliente.chat_stream(spec["model"], mensagens))}
            else:
                r = cliente.chat_with_tools(spec["model"], mensagens, tools=kwargs.get("tools") or [])
            uso = getattr(cliente, "last_usage", None)
            uso = uso if isinstance(uso, dict) else {}
            return ModelResponse(
                role="assistant", content=r.get("content") or None, tool_calls=r.get("tool_calls") or [],
                response_usage=MessageMetrics(
                    input_tokens=uso.get("prompt_tokens", 0), output_tokens=uso.get("completion_tokens", 0),
                    total_tokens=uso.get("prompt_tokens", 0) + uso.get("completion_tokens", 0),
                    cost=uso.get("cost")))

        def em_stream(*args, **kwargs):
            yield responde(*args, **kwargs)

        monkeypatch.setattr(type(modelo), "invoke", lambda self, *a, **k: responde(*a, **k))
        monkeypatch.setattr(type(modelo), "invoke_stream", lambda self, *a, **k: em_stream(*a, **k))
        return modelo

    monkeypatch.setattr(AgnoRuntimeAdapter, "_build_model", constroi)


def pytest_collection_modifyitems(config, items):
    """CI: fica só com a parte da suíte desta máquina (ver tests/sharding.py)."""
    from tests.sharding import parse_shard, shard_of

    shard = parse_shard(os.environ.get("BAUER_TEST_SHARD", ""))
    if shard is None:
        return
    index, total = shard
    keep = [item for item in items if shard_of(item.nodeid, total) == index]
    config.hook.pytest_deselected(items=[i for i in items if shard_of(i.nodeid, total) != index])
    items[:] = keep
