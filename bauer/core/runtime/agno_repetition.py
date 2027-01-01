"""Proteção contra repetição de ferramentas, como ``tool_hook`` do Agno (sprint 91).

Vale para todo agente que o adaptador monta. Os limites são os que o Bauer já
usava (``tool_dedup``, ``tool_guardrails`` e ``tool_loop``); aqui eles passam a
agir em volta de cada chamada:

1. leitura idêntica devolve o resultado anterior, sem executar;
2. falha repetida avisa o modelo e depois bloqueia a chamada;
3. ciclo sem progresso avisa e, se continuar, encerra o turno;
4. sequência longa em que toda ação repete uma anterior, com o mesmo resultado,
   também avisa e encerra, qualquer que seja o tamanho do ciclo.

O estado é por run. Um run não enxerga as chamadas de outro, mesmo que o
adaptador reaproveite o agente.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from inspect import isasyncgen, isawaitable, isgenerator
from typing import Any, Callable

from ...tool_dedup import ToolCallDeduper
from ...tool_effects import call_has_side_effects
from ...tool_guardrails import ToolCallGuardrailController
from ...tool_loop import _args_sig, _detect_loop, _is_failed_result

LOOP_STOPPED = "[Loop detectado — tarefa interrompida automaticamente]"
_MAX_RUNS = 64
#: Delegação idêntica seguida: na terceira avisa; ``_detect_loop`` para na quinta.
_WARN_DELEGATIONS = 3
#: Ações seguidas sem nada novo no turno. Uma edição diferente ou um resultado diferente zera a conta.
_WARN_STALE = 8
_STOP_STALE = 16
#: Duração e horário mudam a cada execução sem que nada tenha avançado.
_CLOCK = re.compile(r"\d+(?:[.,]\d+)?\s?(?:ms|s|segundos?|seconds?|minutos?|minutes?)\b|\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?")

#: Leituras cujo valor muda sem que o agente faça nada: repetir é legítimo.
_VOLATILE = frozenset({
    "datetime_now", "kanban_read", "app_factory_status", "browser_snapshot", "browser_console",
    "browser_get_images", "browser_vision",
})
#: Contam como efeito no ``dry_run``, mas a repetição idêntica é o laço mais
#: comum em uso real. ``execute_code`` ainda invalida as leituras anteriores.
_REPLAYABLE_EFFECTS = frozenset({"web_fetch", "execute_code"})


def parada_por_repeticao(texto: str) -> str:
    """O motivo, se a proteção encerrou o turno; vazio se a resposta é do modelo.

    ``explain_stop`` põe o motivo no fim da resposta. Quem repete turnos
    (``/loop``) precisa disto: sem distinguir, abriria outra rodada para sempre.
    """
    fim = texto.strip().rpartition("\n\n")[2]
    return fim if fim == LOOP_STOPPED or fim.startswith("[SYSTEM HALT]") else ""


class _RunState:
    def __init__(self, bus: Any, run_id: str) -> None:
        self.guardrail = ToolCallGuardrailController(bus=bus, run_id=run_id)
        self.deduper = ToolCallDeduper()
        self.log: list[dict[str, Any]] = []
        self.stopped = ""
        self.seen: set[str] = set()
        self.stale = 0

    def count_stale(self, name: str, args: dict[str, Any], result: str) -> int:
        """Quantas ações seguidas só repetiram o que este turno já tinha feito e visto."""
        if name in _VOLATILE:
            return 0
        mark = hashlib.sha256(f"{name}\0{_args_sig(args)}\0{_CLOCK.sub('', result)}".encode()).hexdigest()
        self.stale = self.stale + 1 if mark in self.seen else 0
        self.seen.add(mark)
        return self.stale


class RepetitionGuard:
    """Hook síncrono que também serve à execução assíncrona do Agno."""

    def __init__(self, bus: Any = None) -> None:
        self._bus = bus
        self._runs: OrderedDict[str, _RunState] = OrderedDict()
        self._lock = threading.RLock()

    def __deepcopy__(self, _memo: Any) -> "RepetitionGuard":
        # O AgentOS copia o agente a cada run; o estado já é separado por run.
        return self

    def stop_reason(self, run_id: str) -> str:
        """Por que o turno foi encerrado; vazio se não foi."""
        with self._lock:
            state = self._runs.get(run_id)
            return state.stopped if state is not None else ""

    def explain_stop(self, run_output: Any) -> None:
        """post_hook: sem ele, quem lê a resposta do Agno (AgentOS) recebe texto vazio."""
        reason = self.stop_reason(str(getattr(run_output, "run_id", "") or ""))
        content = getattr(run_output, "content", None)
        if reason and (content is None or isinstance(content, str)) and reason not in (content or ""):
            run_output.content = f"{content}\n\n{reason}" if content else reason

    def __call__(self, function_name: str, function: Callable[..., Any],
                 arguments: dict[str, Any], run_context: Any = None) -> Any:
        args = dict(arguments or {})
        run_id = str(getattr(run_context, "run_id", "") or "")
        # Sem isto, um run cancelado ainda executaria as ferramentas já pedidas.
        from agno.run.cancel import raise_if_cancelled

        raise_if_cancelled(run_id)
        with self._lock:
            state = self._state(run_id)
            answer = self._before(state, function_name, args)
        if answer is not None:
            return answer
        try:
            result = function(**arguments)
        except Exception as exc:  # noqa: BLE001 — a falha segue para o Agno
            expected = self._failed(state, function_name, args, exc)
            if expected is None:
                raise
            return expected
        if isawaitable(result):
            return self._finish_async(state, function_name, args, result)
        return self._after(state, function_name, args, result)

    async def _finish_async(self, state: _RunState, name: str, args: dict[str, Any], pending: Any) -> Any:
        try:
            result = await pending
        except Exception as exc:  # noqa: BLE001 — a falha segue para o Agno
            expected = self._failed(state, name, args, exc)
            if expected is None:
                raise
            return expected
        return self._after(state, name, args, result)

    def _state(self, run_id: str) -> _RunState:
        state = self._runs.get(run_id)
        if state is None:
            state = self._runs[run_id] = _RunState(self._bus, run_id)
            while len(self._runs) > _MAX_RUNS:
                self._runs.popitem(last=False)
        self._runs.move_to_end(run_id)
        return state

    def _before(self, state: _RunState, name: str, args: dict[str, Any]) -> str | None:
        """Resposta pronta, ou ``None`` para executar."""
        if state.stopped:
            # Demais chamadas da mesma resposta do modelo.
            self._stop(state, state.stopped)
        decision = state.guardrail.before_call(name, args)
        if decision.action == "halt":
            self._stop(state, decision.message)
        if decision.should_halt:
            answer = f"[BLOCKED] {decision.message}"
            return self._annotate(state, name, args, answer, answer)
        cached = state.deduper.check(name, args) if _replayable(name, args) else None
        if cached is None:
            return None
        original = cached.split("\n", 1)[1]
        state.guardrail.after_call(name, args, original, failed=False)
        return self._annotate(state, name, args, original, cached)

    def _stream(self, state: _RunState, name: str, args: dict[str, Any], stream: Any) -> Any:
        """Delegação de Team: o resultado é um fluxo. Conta antes de consumir, para
        o membro não trabalhar de novo quando o turno vai parar."""
        with self._lock:
            state.deduper.clear()  # o membro pode ter mudado qualquer coisa
            try:
                self._annotate(state, name, args, "<fluxo>", "")
            except BaseException:
                if isgenerator(stream):
                    stream.close()
                raise
            sig, equal = _args_sig(args), 0
            for entry in reversed(state.log):
                if entry["tool"] != name or entry["args_sig"] != sig:
                    break
                equal += 1
        if equal < _WARN_DELEGATIONS:
            return stream
        warning = (f"\n\n[AVISO DO SISTEMA] Esta mesma tarefa já foi delegada {equal} vezes seguidas. "
                   "Use as respostas recebidas, mude a tarefa ou conclua.")

        if isgenerator(stream):
            def warned() -> Any:
                yield from stream
                yield warning
            return warned()

        async def awarned() -> Any:
            async for item in stream:
                yield item
            yield warning
        return awarned()

    def _after(self, state: _RunState, name: str, args: dict[str, Any], result: Any) -> Any:
        if isgenerator(result) or isasyncgen(result):
            return self._stream(state, name, args, result)
        if not isinstance(result, str):
            # Outro valor de tool própria do Agno: segue sem ser tocado nem contado.
            result_text, texto = f"<{type(result).__name__}>", False
        else:
            result_text, texto = result, True
        failed = texto and _is_failed_result(result_text)
        with self._lock:
            if _replayable(name, args):
                if texto:
                    state.deduper.record(name, args, result_text, failed=failed)
            elif call_has_side_effects(name, args):
                state.deduper.clear()
            if not texto:
                return result
            decision = state.guardrail.after_call(name, args, result_text, failed=failed)
            shown = f"{result}\n\n{decision.message}" if decision.action == "warn" else result
            return self._annotate(state, name, args, result_text, shown)

    def _failed(self, state: _RunState, name: str, args: dict[str, Any], exc: Exception) -> Any:
        """Conta a falha. Recusa esperada do ToolRouter volta como resultado de
        erro: levantada, o Agno imprimiria um rastro inteiro para cada uma."""
        if type(exc).__module__.partition(".")[0] == "agno":
            return None  # cancelamento, pausa e parada são sinais do Agno, não falhas
        from ...provider_retry import ProviderRetryInterrupted
        from ...tool_router import ToolError

        if isinstance(exc, ProviderRetryInterrupted):
            return None
        with self._lock:
            # Uma gravação que falhou no meio pode ter mudado algo.
            if name == "execute_code" or call_has_side_effects(name, args):
                state.deduper.clear()
            decision = state.guardrail.after_call(name, args, str(exc), failed=True)
            shown = f"{exc}\n\n{decision.message}" if decision.action == "warn" else str(exc)
            shown = self._annotate(state, name, args, f"[Erro: {exc}]", shown)
        if isinstance(exc, ToolError):
            from agno.tools.function import ToolResult

            return ToolResult(content=shown, is_error=True)
        if shown != str(exc):
            raise ToolError(shown) from exc
        return None

    def _annotate(self, state: _RunState, name: str, args: dict[str, Any], result: str, shown: str) -> str:
        """Registra a chamada e aplica a detecção de ciclo."""
        state.log.append({"tool": name, "args_sig": _args_sig(args), "result": result[:300]})
        warning, hard_stop = _detect_loop(state.log)
        stale = state.count_stale(name, args, result)
        if hard_stop or stale >= _STOP_STALE:
            self._stop(state, LOOP_STOPPED)
        if stale == _WARN_STALE:
            warning = (f"[AVISO DO SISTEMA] As últimas {stale} ações repetiram outras já feitas, com o mesmo resultado. "
                       "Mude de estratégia ou conclua com o que já tem; se continuar, a tarefa será interrompida.")
        return f"{shown}\n\n{warning}" if warning else shown

    @staticmethod
    def _stop(state: _RunState, reason: str) -> None:
        from agno.exceptions import StopAgentRun

        state.stopped = reason
        raise StopAgentRun(reason)


def _replayable(name: str, args: dict[str, Any]) -> bool:
    """Só leitura conhecida. Tool desconhecida nunca é respondida de memória:
    um "enviado" repetido sem enviar é pior do que uma chamada a mais."""
    if name in _VOLATILE:
        return False
    return name in _REPLAYABLE_EFFECTS or not call_has_side_effects(name, args)


def guard_of(agent: Any) -> RepetitionGuard | None:
    for hook in getattr(agent, "tool_hooks", None) or []:
        if isinstance(hook, RepetitionGuard):
            return hook
    return None
