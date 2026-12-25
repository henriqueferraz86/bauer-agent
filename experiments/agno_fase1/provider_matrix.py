"""Matriz provider x recurso com modelos reais (plano 069, fase 1).

Uso: python experiments/agno_fase1/provider_matrix.py provider:modelo [...]
A config vem de BAUER_CONFIG. Provider em nuvem gasta créditos: cada modelo faz
no máximo 6 chamadas de até ~300 tokens.
"""

import os
import sys
import time

from agno.agent import Agent

from bauer.config_loader import load_config
from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter

cfg = load_config(os.environ["BAUER_CONFIG"])


def provar(provider, nome):
    model = AgnoRuntimeAdapter(config=cfg)._build_model({"provider": provider, "model": nome})
    if hasattr(model, "max_tokens"):
        model.max_tokens = 300
    chamadas = []

    def estoque_do_produto(codigo: str) -> str:
        """Consulta o estoque de um produto pelo código.

        Args:
            codigo: código do produto, por exemplo "A7".
        """
        chamadas.append(codigo)
        return "4817 unidades"

    def agente(tools=None):
        return Agent(model=model, tools=tools, telemetry=False, retries=0, tool_call_limit=2,
                     instructions="Responda em uma frase curta.")

    def chat():
        r = agente().run("Quanto é 2+2? Responda só o número.")
        return r.status.value, "4" in str(r.content), r.metrics

    def tool():
        r = agente([estoque_do_produto]).run("Use a ferramenta e diga o estoque do produto A7.")
        return r.status.value, chamadas == ["A7"] and "4817" in str(r.content).replace(".", "").replace(",", ""), r.metrics

    def stream():
        chamadas.clear()
        partes, fim = [], None
        for ev in agente([estoque_do_produto]).run("Use a ferramenta e diga o estoque do produto A7.",
                                                   stream=True, stream_events=True):
            if ev.event == "RunContent" and ev.content:
                partes.append(str(ev.content))
            if ev.event in {"RunCompleted", "RunError"}:
                fim = ev
        texto = "".join(partes).replace(".", "").replace(",", "")
        return fim.event, bool(chamadas) and "4817" in texto and len(partes) > 1, getattr(fim, "metrics", None)

    for caso, fn in (("chat", chat), ("tool", tool), ("stream", stream)):
        t = time.time()
        try:
            status, ok, m = fn()
            print(f"{provider}:{nome:34} {caso:7} {'OK' if ok else 'FALHOU':7} {status:13} "
                  f"tokens={getattr(m, 'total_tokens', None)} custo={getattr(m, 'cost', None)} "
                  f"tools={chamadas} {time.time() - t:.1f}s", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{provider}:{nome:34} {caso:7} EXCECAO {type(e).__name__}: {str(e)[:160]}", flush=True)


for alvo in sys.argv[1:]:
    provar(*alvo.split(":", 1))
