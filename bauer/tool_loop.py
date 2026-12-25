"""Detecção de laço em chamadas de ferramenta, comum aos dois motores."""

from __future__ import annotations

import hashlib
import json

# ─── Loop detection ────────────────────────────────────────────────────────────
# Protege contra modelos que ficam chamando a mesma tool repetidamente.
# Fingerprint = tool_name + primeiros 100 chars do resultado; para chamadas
# BEM-SUCEDIDAS, inclui também o hash dos args (evita falso-positivo em
# list_dir("a"), list_dir("b")...). Para chamadas com ERRO, ignora os args —
# um modelo preso tentando args diferentes pro mesmo erro ainda conta como
# repetição (ver _loop_fp).
_LOOP_REPEAT_HARD  = 5   # N° de repetições consecutivas → hard stop imediato
_LOOP_OSCIL_WINDOW = 6   # Janela de calls para detectar padrão A→B→A→B

def _args_sig(args: object) -> str:
    """Hash curto dos args — distingue chamadas com args diferentes (evita falso-positivo no loop)."""
    try:
        raw = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
        return hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest()[:8]
    except Exception:
        return ""

def _is_failed_result(result: str) -> bool:
    """True se o resultado de uma tool indica erro/bloqueio — mesma convenção
    de prefixo usada em toda a base ("[Erro: ...]", "[BLOCKED] ...")."""
    return result.startswith("[Erro:") or result.startswith("[BLOCKED]")


def _loop_fp(entry: dict) -> str:
    """Fingerprint de loop: nome + primeiros 100 chars do resultado, com
    args_sig incluído SÓ quando o resultado foi bem-sucedido.

    Motivo da distinção (bug real, 2026-07-02): um modelo pequeno preso
    tentando a mesma tool sem conseguir montar os args certos varia os args
    a cada tentativa (às vezes {}, às vezes um nome de campo errado) — mas o
    ERRO é sempre o mesmo ("run_command requer 'command'."). Incluir
    args_sig incondicionalmente (P2.1, commit 5047d34) fazia cada tentativa
    malformada gerar uma fingerprint DIFERENTE, nunca acumulando as 5
    repetições consecutivas necessárias pro hard-stop — o modelo repetia o
    mesmo erro indefinidamente sem nenhuma proteção.
    Para resultados de SUCESSO, args_sig continua incluído — é o que evita o
    falso-positivo original que motivou adicioná-lo (list_dir("a"),
    list_dir("b"), list_dir("c") são legítimos mesmo com resultado inicial
    parecido; aí SIM os args diferentes devem contar como tentativas distintas).
    """
    result = entry.get("result", "")
    # Replays do deduper vêm prefixados com um aviso que ESCALA a cada
    # repetição ("[dedup] 2ª repetição…", "3ª…") — sem normalizar, cada replay
    # gera uma fingerprint diferente e o hard-stop nunca acumula as 5
    # repetições (bug real: modelo repetiu a mesma call 150x até estourar o
    # budget). O resultado subjacente vem após o \n do aviso.
    if result.startswith("[dedup]") and "\n" in result:
        result = result.split("\n", 1)[1]
    if _is_failed_result(result):
        return f"{entry['tool']}:{result[:100]}"
    sig = entry.get("args_sig", "")
    return f"{entry['tool']}:{sig}:{result[:100]}"


def _detect_loop(tool_log: list[dict]) -> tuple[str | None, bool]:
    """Analisa tool_log em busca de loops e oscilações.

    Returns:
        (warning_msg, is_hard_stop)
        warning_msg: None se sem loop; string de alerta se loop detectado.
        is_hard_stop: True → interromper o loop imediatamente.
    """
    if not tool_log:
        return None, False

    # ── 1. Repetição consecutiva (mesma fingerprint N vezes seguidas) ──────────
    last_fp = _loop_fp(tool_log[-1])
    consecutive = 0
    for entry in reversed(tool_log):
        if _loop_fp(entry) == last_fp:
            consecutive += 1
        else:
            break

    last_tool = tool_log[-1]["tool"]

    if consecutive >= _LOOP_REPEAT_HARD:
        # Telemetria: loops hard-stop viram incidentes → testes de regressão
        try:
            from .incidents import record_incident
            record_incident(
                "tool_loop_hard_stop",
                tool=last_tool,
                consecutive=consecutive,
                tool_log_size=len(tool_log),
                recent_tools=[e["tool"] for e in tool_log[-8:]],
            )
        except Exception:
            pass
        return None, True  # hard stop silencioso

    # ── 2. Oscilação A→B→A→B (últimas N calls alternam entre 2 tools) ─────────
    if len(tool_log) >= _LOOP_OSCIL_WINDOW:
        recent_names = [e["tool"] for e in tool_log[-_LOOP_OSCIL_WINDOW:]]
        evens = set(recent_names[::2])
        odds  = set(recent_names[1::2])
        if len(evens) == 1 and len(odds) == 1 and evens != odds:
            tool_a, tool_b = next(iter(evens)), next(iter(odds))
            msg = (
                f"[AVISO DO SISTEMA — OSCILAÇÃO DETECTADA] Você está alternando "
                f"entre '{tool_a}' e '{tool_b}' repetidamente ({_LOOP_OSCIL_WINDOW} calls). "
                "Isso indica um ciclo sem progresso. Mude de estratégia, "
                "combine os resultados já obtidos ou conclua a tarefa."
            )
            return msg, False  # soft warning (pode ser legítimo em alguns casos)

    return None, False
