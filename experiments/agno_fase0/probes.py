"""Provas da Fase 0 (plano 069): o Agno sustenta as garantias do Kernel?

Uso: uv run python experiments/agno_fase0/probes.py [nome...]
Sem rede e sem provider: modelo falso que registra cada chamada.
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

from agno.agent import Agent
from agno.db.sqlite import SqliteDb
from agno.exceptions import CheckTrigger, InputCheckError, OutputCheckError
from agno.metrics import MessageMetrics
from agno.models.base import Model
from agno.models.response import ModelResponse
from agno.run.cancel import raise_if_cancelled, set_cancellation_manager
from agno.run.cancellation_management.in_memory_cancellation_manager import (
    InMemoryRunCancellationManager,
)
from agno.tools import tool


class Falso(Model):
    """Roteiro de respostas; cada chamada vira uma linha em ``log``."""

    def __init__(self, roteiro, log: Path, pausa: float = 0.0):
        super().__init__(id="falso")
        self.roteiro, self.log, self.pausa = roteiro, log, pausa

    def _proxima(self, messages):
        n = len(self.log.read_text().splitlines()) if self.log.exists() else 0
        with self.log.open("a") as f:
            f.write("chamada\n")
        if self.pausa:
            time.sleep(self.pausa)
        if messages and messages[-1].role == "tool":
            item = "fim apos tool"
        else:
            item = self.roteiro[min(n, len(self.roteiro) - 1)]
        uso = MessageMetrics(input_tokens=100, output_tokens=10, total_tokens=110)
        if isinstance(item, tuple):
            nome, args = item
            return ModelResponse(role="assistant", content="", response_usage=uso, tool_calls=[
                {"id": f"c{n}", "type": "function",
                 "function": {"name": nome, "arguments": json.dumps(args)}}])
        return ModelResponse(role="assistant", content=item, response_usage=uso)

    def invoke(self, *a, **k):
        return self._proxima(k.get("messages") or [])

    async def ainvoke(self, *a, **k):
        return self.invoke(*a, **k)

    def invoke_stream(self, *a, **k):
        r = self._proxima(k.get("messages") or [])
        if r.tool_calls:
            yield r
            return
        for p in str(r.content).split(" "):
            yield ModelResponse(role="assistant", content=p + " ")
        yield ModelResponse(role="assistant", response_usage=r.response_usage)

    async def ainvoke_stream(self, *a, **k):
        for x in self.invoke_stream(*a, **k):
            yield x

    def _parse_provider_response(self, response, **k):
        return response

    def _parse_provider_response_delta(self, response):
        return response


def chamadas(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


def status_no_banco(db_file: Path, run_id: str):
    r = SqliteDb(db_file=str(db_file)).get_run(run_id)
    if r is None:
        return None
    s = r.get("status") if isinstance(r, dict) else getattr(r, "status", None)
    return getattr(s, "value", s)


def _dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="agno-fase0-"))


def fecha(hook):
    """Falha fechada: qualquer erro do hook vira bloqueio."""
    def protegido(run_input):
        try:
            hook(run_input)
        except InputCheckError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise InputCheckError(f"governanca indisponivel: {exc}", check_trigger=CheckTrigger.INPUT_NOT_ALLOWED) from exc
    return protegido


def p1_pre_hook():
    def bloqueia(run_input):
        raise InputCheckError("kill-switch ligado", check_trigger=CheckTrigger.INPUT_NOT_ALLOWED)

    def quebra(run_input):
        raise RuntimeError("banco de policy fora do ar")

    for nome, hook in (("InputCheckError", bloqueia), ("erro comum", quebra), ("erro comum, fail-closed", fecha(quebra))):
        for stream in (False, True):
            d = _dir()
            log = d / "log"
            ag = Agent(model=Falso(["ola mundo"], log), db=SqliteDb(db_file=str(d / "a.db")), pre_hooks=[hook], telemetry=False)
            if stream:
                evs = [e.event for e in ag.run("oi", stream=True, stream_events=True, run_id="r1")]
                extra = evs[-1]
            else:
                extra = ag.run("oi", run_id="r1").status.value
            print(f"  {nome:24} stream={stream!s:5} chamadas_llm={chamadas(log)} fim={extra} banco={status_no_banco(d / 'a.db', 'r1')}")


def p2_post_hook():
    def reprova(run_output):
        raise OutputCheckError("gate reprovado", check_trigger=CheckTrigger.OUTPUT_NOT_ALLOWED)

    def quebra(run_output):
        raise RuntimeError("gate quebrou")

    for nome, hook in (("OutputCheckError", reprova), ("erro comum", quebra)):
        for stream in (False, True):
            d = _dir()
            ag = Agent(model=Falso(["texto ja enviado"], d / "log"), db=SqliteDb(db_file=str(d / "a.db")), post_hooks=[hook], telemetry=False)
            if stream:
                evs = list(ag.run("oi", stream=True, stream_events=True, run_id="r1"))
                texto = "".join(str(e.content or "") for e in evs if e.event == "RunContent")
                fim = [e.event for e in evs][-1] + f" texto_visto={texto!r}"
            else:
                r = ag.run("oi", run_id="r1")
                fim = f"{r.status.value} content={r.content!r}"
            print(f"  {nome:18} stream={stream!s:5} fim={fim} banco={status_no_banco(d / 'a.db', 'r1')}")


def _agente_aprovacao(d: Path) -> Agent:
    @tool(requires_confirmation=True)
    def apagar(nome: str) -> str:
        """Apaga."""
        with (d / "efeitos").open("a") as f:
            f.write(nome + "\n")
        return "apagado"

    return Agent(id="ap", model=Falso([("apagar", {"nome": "x"})], d / "log"), db=SqliteDb(db_file=str(d / "a.db")), tools=[apagar], telemetry=False)


def p3_pausa_reinicio():
    for decisao in ("sim", "nao"):
        d = _dir()
        for passo in ("inicia", decisao, decisao):
            r = subprocess.run([sys.executable, __file__, "_p3", str(d), passo], capture_output=True, text=True, timeout=60)
            print(f"  [{decisao}] processo '{passo}':", (r.stdout.strip() or r.stderr.strip()[-300:]))
        ef = (d / "efeitos").read_text().split() if (d / "efeitos").exists() else []
        print(f"  [{decisao}] efeitos={ef} banco={status_no_banco(d / 'a.db', 'r1')}")


def _reivindica(d: Path) -> bool:
    """Troca atomica pendente -> decidida: so um processo ganha."""
    with sqlite3.connect(d / "claim.db", timeout=10) as c:
        c.execute("create table if not exists claim(run_id text primary key)")
        return c.execute("insert or ignore into claim values('r1')").rowcount == 1


def _p3(d: str, passo: str):
    p = Path(d)
    if passo == "sim+claim":
        if not _reivindica(p):
            print("ja decidida")
            return
        passo = "sim"
    ag = _agente_aprovacao(p)
    if passo == "inicia":
        r = ag.run("apague x", run_id="r1", session_id="s1")
        print(r.status.value, "efeito_antes_de_aprovar=", (p / "efeitos").exists())
        return
    salvo = ag.get_run_output(run_id="r1", session_id="s1")
    for req in salvo.active_requirements:
        req.confirm() if passo == "sim" else req.reject()
    try:
        r = ag.continue_run(run_id="r1", session_id="s1", requirements=salvo.requirements)
        print(r.status.value, repr(r.content))
    except Exception as e:  # noqa: BLE001
        print("excecao", type(e).__name__, str(e)[:120])


class ArquivoCancel(InMemoryRunCancellationManager):
    """Prova minima: intencao de cancelar compartilhada pelo sistema de arquivos."""

    def __init__(self, d: Path):
        super().__init__()
        self.d = d

    def is_cancelled(self, run_id):
        return (self.d / f"{run_id}.cancel").exists() or super().is_cancelled(run_id)

    async def ais_cancelled(self, run_id):
        return self.is_cancelled(run_id)

    def raise_if_cancelled(self, run_id):
        if self.is_cancelled(run_id):
            super().cancel_run(run_id)
        super().raise_if_cancelled(run_id)

    async def araise_if_cancelled(self, run_id):
        self.raise_if_cancelled(run_id)


def _checa_cancel(run_context, function_call, arguments):
    raise_if_cancelled(run_context.run_id)
    return function_call(**arguments)


def _agente_lento(d: Path, hook: bool = False, checkpoint=None) -> Agent:
    def passo(n: int = 0) -> str:
        """Um passo."""
        time.sleep(0.2)
        return "ok"

    class Laco(Falso):
        def _proxima(self, messages):
            if messages and messages[-1].role == "tool" and chamadas(self.log) < 30:
                messages = messages[:-1] + [type("M", (), {"role": "user"})()]
            return super()._proxima(messages)

    return Agent(id="l", model=Laco([("passo", {"n": 1})], d / "log"), db=SqliteDb(db_file=str(d / "a.db")), tools=[passo], telemetry=False,
                 tool_hooks=[_checa_cancel] if hook else None, checkpoint=checkpoint)


def _p4(d: str, modo: str):
    p = Path(d)
    if modo.startswith("arquivo"):
        set_cancellation_manager(ArquivoCancel(p))
    ck = modo.split(":")[1] if ":" in modo else None
    r = _agente_lento(p, hook=modo == "arquivo+hook", checkpoint=ck).run("va", run_id="r1", session_id="s1")
    m = r.metrics
    print(json.dumps({"status": r.status.value, "tokens": getattr(m, "total_tokens", None)}))


def p4_p5_cancelar():
    for modo in ("memoria", "arquivo", "arquivo+hook"):
        d = _dir()
        proc = subprocess.Popen([sys.executable, __file__, "_p4", str(d), modo], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        while chamadas(d / "log") < 3:
            time.sleep(0.05)
        antes = chamadas(d / "log")
        if modo == "memoria":
            subprocess.run([sys.executable, "-c", "from agno.agent import Agent; Agent.cancel_run('r1')"], check=True)
        else:
            (d / "r1.cancel").touch()
        out = proc.communicate(timeout=60)[0].strip().splitlines()[-1]
        r = json.loads(out)
        esperado = 110 * chamadas(d / "log")
        print(f"  {modo:12} status={r['status']} llm_ate_cancelar={antes} llm_total={chamadas(d / 'log')} tokens={r['tokens']} (gastos={esperado}) banco={status_no_banco(d / 'a.db', 'r1')}")


def p5_stream_e_desconexao():
    for hook in (False, True):
        d, rid = _dir(), f"stream-{hook}"
        ag = _agente_lento(d, hook=hook)
        threading.Timer(0.9, lambda rid=rid: Agent.cancel_run(rid)).start()
        evs = list(ag.run("va", stream=True, stream_events=True, run_id=rid, session_id="s1"))
        r = ag.get_run_output(run_id=rid, session_id="s1")
        print(f"  cancel em stream hook={hook!s:5} fim={[e.event for e in evs][-3:]} llm={chamadas(d / 'log')} banco={status_no_banco(d / 'a.db', rid)} tokens={getattr(r.metrics, 'total_tokens', None)} (gastos={110 * chamadas(d / 'log')})")
    for ck in (None, "tool-batch", "runs"):
        d, rid = _dir(), f"desc-{ck}"
        ag = _agente_lento(d, checkpoint=ck)
        g = ag.run("va", stream=True, stream_events=True, run_id=rid, session_id="s1")
        for e in g:
            if e.event == "ToolCallCompleted":
                break
        g.close()
        r = ag.get_run_output(run_id=rid, session_id="s1")
        print(f"  desconexao checkpoint={ck!s:10} banco={status_no_banco(d / 'a.db', rid)} tokens={getattr(getattr(r, 'metrics', None), 'total_tokens', None)} (gastos={110 * chamadas(d / 'log')})")


def p6_morte():
    for ck in ("", ":tool-batch", ":runs"):
        d = _dir()
        proc = subprocess.Popen([sys.executable, __file__, "_p4", str(d), "memoria" + ck], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while chamadas(d / "log") < 4 and proc.poll() is None:
            time.sleep(0.05)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
        r = Agent(db=SqliteDb(db_file=str(d / "a.db"))).get_run_output(run_id="r1", session_id="s1")
        print(f"  SIGKILL checkpoint={ck or None!s:12} banco={status_no_banco(d / 'a.db', 'r1')} msgs={len(getattr(r, 'messages', None) or [])} tokens={getattr(getattr(r, 'metrics', None), 'total_tokens', None)} (gastos={110 * chamadas(d / 'log')})")


def p7_aprovacao_simultanea():
    for passo in ("sim", "sim+claim"):
        efeitos = []
        for _ in range(8):
            d = _dir()
            _agente_aprovacao(d).run("apague x", run_id="r1", session_id="s1")
            ps = [subprocess.Popen([sys.executable, __file__, "_p3", str(d), passo], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(2)]
            for x in ps:
                x.wait(timeout=60)
            efeitos.append(len((d / "efeitos").read_text().split()) if (d / "efeitos").exists() else 0)
        print(f"  {passo:10} execucoes da acao por tentativa: {efeitos}")


def p8_desconexao_drenada():
    """Cliente saiu: pedir cancelamento e continuar lendo, em vez de fechar o gerador."""
    d = _dir()
    ag = _agente_lento(d, hook=True)
    for n, _ in enumerate(ag.run("va", stream=True, stream_events=True, run_id="dren", session_id="s1")):
        if n == 6:
            Agent.cancel_run("dren")
    r = ag.get_run_output(run_id="dren", session_id="s1")
    print(f"  banco={status_no_banco(d / 'a.db', 'dren')} tokens={r.metrics.total_tokens} (gastos={110 * chamadas(d / 'log')})")


def p9_team_e_async():
    import asyncio

    from agno.team import Team

    def quebra(run_input):
        raise RuntimeError("policy fora do ar")

    for nome, hook in (("erro comum", quebra), ("fail-closed", fecha(quebra))):
        d = _dir()
        ag = Agent(model=Falso(["ola"], d / "log"), pre_hooks=[hook], telemetry=False)
        r = asyncio.run(ag.arun("oi"))
        print(f"  Agent.arun {nome:12} llm={chamadas(d / 'log')} fim={r.status.value}")
        d = _dir()
        t = Team(members=[Agent(name="m", model=Falso(["x"], d / "m"), telemetry=False)], model=Falso(["ola"], d / "log"), pre_hooks=[hook], telemetry=False)
        r = t.run("oi")
        print(f"  Team.run   {nome:12} llm={chamadas(d / 'log')} fim={r.status.value}")


def p10_workflow_sem_llm():
    from agno.workflow import Step, StepInput, StepOutput, Workflow

    def ok(step_input: StepInput) -> StepOutput:
        return StepOutput(content="consolidado")

    def erro(step_input: StepInput) -> StepOutput:
        raise RuntimeError("falhou de verdade")

    for nome, fn, extra in (("ok", ok, {}), ("erro", erro, {}), ("erro+skip0", erro, {"skip_on_failure": False})):
        d = _dir()
        w = Workflow(name="w", db=SqliteDb(db_file=str(d / "a.db")), steps=[Step(name="s", executor=fn, max_retries=0, **extra)], telemetry=False)
        try:
            r = w.run("va", run_id="w1", session_id="s1")
            print(f"  funcao {nome:10} fim={r.status.value} banco={status_no_banco(d / 'a.db', 'w1')}")
        except Exception as e:  # noqa: BLE001
            print(f"  funcao {nome:10} excecao={type(e).__name__} banco={status_no_banco(d / 'a.db', 'w1')}")


PROVAS = {f.__name__: f for f in (p1_pre_hook, p2_post_hook, p3_pausa_reinicio, p4_p5_cancelar, p5_stream_e_desconexao, p6_morte, p7_aprovacao_simultanea,
                                  p8_desconexao_drenada, p9_team_e_async, p10_workflow_sem_llm)}

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("_p3", "_p4"):
        globals()[sys.argv[1]](*sys.argv[2:])
    else:
        import logging
        logging.disable(logging.CRITICAL)
        for n in (sys.argv[1:] or PROVAS):
            print(n)
            try:
                PROVAS[n]()
            except Exception:  # noqa: BLE001
                print("  FALHOU A PROVA:", traceback.format_exc()[-900:])
