"""Tools de execucao: run_command, execute_code, delegate_task.

Mixin herdado por ToolRouter. Inclui o cluster de helpers que resolvem o
interpretador Python e o config.yaml para rodar bauer dentro do sandbox
(usados so por estas tools) e a denylist de codigo perigoso.
"""

from __future__ import annotations

import re
import logging
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from ..channel_execution import deliver_background_completion
from ..privacy import redact_text
from ..execution_control import checkpoint_execution
from ..process_control import controlled_popen, process_owner, run_process
from ..provider_retry import ProviderRetryInterrupted
from ..runtime_ids import get_runtime_ids
from ..shell_runner import ShellError, validate_command_syntax
from .base import ToolError


logger = logging.getLogger("bauer.tools.execution")

_CODE_DENYLIST: list[tuple] = [
    (re.compile(r"\bos\.system\s*\("),
     "os.system() — use a tool run_command ou shell_runner"),
    (re.compile(r"\bsubprocess\b.{0,120}shell\s*=\s*True", re.DOTALL),
     "subprocess com shell=True — use shell=False com lista de args"),
    (re.compile(r"\bshutil\.rmtree\s*\(\s*[\"'/]"),
     "shutil.rmtree em caminho absoluto/raiz"),
    (re.compile(r"\bos\.(remove|unlink)\s*\(\s*[\"'/]"),
     "os.remove/unlink em caminho absoluto"),
    (re.compile(r"\beval\s*\(\s*(?:open|input|__import__)"),
     "eval(open(...)) / eval(input(...)) — exec de código dinâmico"),
]


def code_denylist_reason(code: str) -> str | None:
    """Return the fixed denial label for blocked Python code, if any."""
    for pattern, label in _CODE_DENYLIST:
        if pattern.search(code):
            return str(label)
    return None


_BAUER_PYTHON_CACHE: dict[str, str] = {}  # workspace_str -> python_path
_BAUER_CONFIG_CACHE: dict[str, str] = {}  # workspace_str -> config_yaml_path


def _find_bauer_config(workspace: Path) -> str | None:
    """Acha o config.yaml subindo a arvore a partir do workspace.

    Como o run_command executa subprocessos com cwd=workspace (sandbox),
    `bauer X` chamadas dentro do sandbox precisam apontar para o config.yaml
    da raiz do projeto — senao falha com 'Arquivo de config nao encontrado'.

    Returns absolute path quando achar, None caso contrario.
    """
    key = str(workspace)
    if key in _BAUER_CONFIG_CACHE:
        cached = _BAUER_CONFIG_CACHE[key]
        return cached or None

    search = Path(workspace).resolve()
    for _ in range(5):  # sobe ate 5 niveis
        candidate = search / "config.yaml"
        if candidate.exists():
            result = str(candidate).replace("\\", "/")
            _BAUER_CONFIG_CACHE[key] = result
            return result
        parent = search.parent
        if parent == search:
            break
        search = parent

    _BAUER_CONFIG_CACHE[key] = ""
    return None


def _find_bauer_python(workspace: Path) -> str:
    """Encontra o interpretador Python correto para rodar `python -m bauer.cli`.

    Estratégia (em ordem de prioridade):
    1. Python atual (sys.executable) — se bauer for importável a partir dele.
    2. .venv do projeto — sobe a árvore do workspace procurando .venv/Scripts/python.
    3. `python` no PATH — fallback genérico.

    Resultado em cache por workspace para evitar subprocessos repetidos.
    """
    import sys
    import shutil as _shutil

    key = str(workspace)
    if key in _BAUER_PYTHON_CACHE:
        return _BAUER_PYTHON_CACHE[key]

    def _can_import_bauer(python_path: str) -> bool:
        try:
            # nosec: args são hardcoded — nenhum input do usuário; shell=False (default)
            r = run_process(
                [python_path, "-c", "import bauer.cli"],
                capture_output=True, timeout=5,
            )
            return r.returncode == 0
        except ProviderRetryInterrupted:
            raise
        except Exception:
            return False

    result: str | None = None

    # 1) Python do processo atual
    current = sys.executable
    if current and _can_import_bauer(current):
        result = current.replace("\\", "/")

    # 2) Venv do projeto — sobe a árvore a partir do workspace
    if result is None:
        search_root = workspace
        for _ in range(5):  # sobe até 5 níveis
            for venv_name in (".venv", "venv", ".env"):
                for python_rel in (
                    Path(venv_name) / "Scripts" / "python.exe",  # Windows
                    Path(venv_name) / "bin" / "python",           # Linux/Mac
                ):
                    candidate = search_root / python_rel
                    if candidate.exists() and _can_import_bauer(str(candidate)):
                        result = str(candidate).replace("\\", "/")
                        break
                if result:
                    break
            if result:
                break
            parent = search_root.parent
            if parent == search_root:
                break
            search_root = parent

    # 3) `python` no PATH
    if result is None:
        fallback = _shutil.which("python") or _shutil.which("python3") or "python"
        result = fallback.replace("\\", "/")

    _BAUER_PYTHON_CACHE[key] = result
    return result


def _delegate_local_only(router: Any) -> bool:
    """A sessão roda com `--local` (atributo do router ou marca de processo)?"""
    from ..model_router import local_only_active

    return bool(getattr(router, "_local_only", False)) or local_only_active()


def _url_is_local(url: str) -> bool:
    from urllib.parse import urlparse

    from ..model_router import _HOSTS_LOCAIS

    try:
        host = (urlparse(str(url or "")).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    return host in _HOSTS_LOCAIS


def _client_is_local(client: Any) -> bool:
    """O client LLM fala com um modelo desta máquina? Desconhecido = não (falha fechado)."""
    from ..model_router import provider_e_local

    provider = str(getattr(client, "_provider", "") or "")
    if provider and provider_e_local(provider):
        return True
    if "ollama" in type(client).__name__.lower():
        return True
    return _url_is_local(str(getattr(client, "host", "") or getattr(client, "base_url", "") or ""))


class ExecToolsMixin:
    """run_command (shell), execute_code (sandbox Python) e delegate_task (sub-agente)."""

    def _make_run_command(self, shell_runner):
        def _run_command(args: dict) -> str:
            cmd = args.get("command")
            if not cmd:
                raise ToolError("run_command requer 'command'.")
            confirm = args.get("confirm", False)
            if not isinstance(confirm, bool):
                raise ToolError("run_command: 'confirm' deve ser true ou false.")
            background = args.get("background", False)
            if not isinstance(background, bool):
                raise ToolError("run_command: 'background' deve ser true ou false.")
            # Validate the original input before rewrites, helper subprocesses
            # or builtin guidance can hide unsupported shell syntax.
            try:
                validate_command_syntax(cmd)
            except ShellError as exc:
                raise ToolError(str(exc)) from exc

            # Transparência: `bauer <sub>` ou `python -m bauer <sub>`
            #   → `<venv_python> -m bauer.cli <sub> --config <root>/config.yaml`
            # Resolve tres problemas:
            #   1. AppLocker bloqueando bauer.exe no venv
            #   2. `python` do sistema sem venv ativo → ModuleNotFoundError: typer
            #   3. cwd=workspace (sandbox) sem config.yaml → "Erro de config: arquivo nao encontrado"
            cmd_str = str(cmd).strip()
            _is_bauer_cmd = False
            _rest = ""
            if cmd_str == "bauer" or cmd_str.startswith("bauer "):
                _rest = cmd_str[len("bauer"):].strip()
                _is_bauer_cmd = True
            else:
                import re as _re_pre
                _py_bauer = _re_pre.match(
                    r"^(python3?|py)\s+-m\s+bauer(?:\.cli)?(.*)", cmd_str, _re_pre.IGNORECASE
                )
                if _py_bauer:
                    _rest = _py_bauer.group(2).strip()
                    _is_bauer_cmd = True

            if _is_bauer_cmd:
                python = _find_bauer_python(shell_runner.workspace)
                # Injeta --config <root>/config.yaml se nao explicitamente passado.
                # IMPORTANTE: typer nao tem --config global; cada subcomando declara
                # o seu. Por isso anexamos AO FINAL (depois de subcomandos), e so se
                # _rest tiver pelo menos um token (sem subcomando, --config eh inutil).
                cfg_path = _find_bauer_config(shell_runner.workspace)
                if cfg_path and _rest and "--config" not in _rest:
                    _rest = f"{_rest} --config \"{cfg_path}\""
                cmd_str = f'"{python}" -m bauer.cli {_rest}' if _rest else f'"{python}" -m bauer.cli'

            # `cd` é builtin do shell — não existe como processo externo.
            # Retorna orientação em vez de erro opaco da allowlist.
            import sys
            import re as _re
            _cd_match = _re.match(r"^cd\s+(.+)$", cmd_str.strip())
            if cmd_str.strip() == "cd" or _cd_match:
                target = _cd_match.group(1).strip() if _cd_match else "."
                return (
                    f"[run_command] 'cd' nao pode ser executado como subprocesso — "
                    f"e um builtin do shell sem efeito fora dele.\n"
                    f"Alternativas:\n"
                    f"  • Use 'list_dir' com path='{target}' para listar o diretorio\n"
                    f"  • Use 'read_file' com path='{target}/arquivo' para ler arquivos\n"
                    f"  • Passe o caminho completo nos proximos comandos: "
                    f"  run_command 'python {target}/script.py'"
                )

            # `which` nao existe no Windows — traduz automaticamente para `where`.
            if sys.platform == "win32":
                _which_match = _re.match(r"^which\s+(.+)$", cmd_str.strip())
                if _which_match:
                    cmd_str = f"where {_which_match.group(1)}"

                # `dir` no Windows e builtin do CMD — nao existe como executavel
                # com shell=False. Sugere usar tool list_dir (sem subprocess).
                if _re.match(r"^dir(\s|$)", cmd_str.strip()):
                    return (
                        "[run_command] 'dir' e builtin do CMD do Windows e nao funciona "
                        "como subprocesso com shell=False.\n"
                        "Use a tool 'list_dir' (path='.') em vez de run_command."
                    )

                # `cat`, `head`, `tail` no Windows podem nao estar disponiveis
                # (so existem com Git bash / WSL). Sugere usar tool read_file.
                _cat_head_tail = _re.match(r"^(cat|head|tail)\s+(.+)$", cmd_str.strip())
                if _cat_head_tail:
                    cmd_name = _cat_head_tail.group(1)
                    target = _cat_head_tail.group(2).split()[0]
                    return (
                        f"[run_command] '{cmd_name}' pode nao estar disponivel no Windows.\n"
                        f"Para ler arquivos, prefira a tool 'read_file' com path='{target}'."
                    )

            # ── Modo background (G17.3) ────────────────────────────────────
            # Lança destacado e registra no mesmo registry da tool 'process'
            # (start/poll/log/kill). Mantem o gate de seguranca via validate().
            if background:
                import subprocess as _sp
                import threading as _th
                try:
                    cmd_args = shell_runner.validate(cmd_str, confirm=confirm)
                except ShellError as exc:
                    raise ToolError(str(exc)) from exc
                try:
                    proc = controlled_popen(
                        cmd_args,
                        cwd=str(shell_runner.workspace),
                        stdout=_sp.PIPE, stderr=_sp.PIPE, stdin=_sp.PIPE,
                        text=True, encoding="utf-8", errors="replace",
                        shell=False,
                    )
                except FileNotFoundError:
                    raise ToolError(f"Comando nao encontrado: '{cmd_args[0]}'.")
                except OSError as exc:
                    raise ToolError(f"Erro ao iniciar background: {exc}") from exc

                pid_str = str(proc.pid)
                stdout_buf: list[str] = []
                stderr_buf: list[str] = []

                def _reader(stream, buf):
                    try:
                        for line in stream:
                            buf.append(line)
                    except Exception:
                        pass

                reader_stdout = _th.Thread(
                    target=_reader, args=(proc.stdout, stdout_buf), daemon=True,
                )
                reader_stderr = _th.Thread(
                    target=_reader, args=(proc.stderr, stderr_buf), daemon=True,
                )
                reader_stdout.start()
                reader_stderr.start()
                started_at = time.monotonic()
                self._processes[pid_str] = {
                    "proc": proc,
                    "owner": process_owner(),
                    "label": cmd_str[:40],
                    "command": cmd_str,
                    "stdout_buf": stdout_buf,
                    "stderr_buf": stderr_buf,
                    "started_at": started_at,
                }

                # Sprint 43 (plano 063): captura a origem (sessão do canal
                # que disparou este background) NO MOMENTO da criação — não
                # resolvida depois. `get_runtime_ids()` já devolve o
                # session_id correto aqui porque `_run_command` roda dentro
                # de `TurnMetrics.context()` (channel_governance.py:98),
                # ativo no Agno
                # (plano 062). CLI/testes sem canal não têm runtime ids
                # instalados — `origin_session_id` fica `None` e nenhum
                # watcher é criado (sem canal, não há onde entregar).
                runtime_ids = get_runtime_ids()
                origin_session_id = runtime_ids[0] if runtime_ids else None
                self._processes[pid_str]["origin_session_id"] = origin_session_id

                if origin_session_id is not None:
                    def _watch_and_deliver(
                        _proc=proc, _pid=pid_str, _cmd=cmd_str,
                        _session_id=origin_session_id, _started_at=started_at,
                        _stdout_buf=stdout_buf, _stderr_buf=stderr_buf,
                        _reader_stdout=reader_stdout, _reader_stderr=reader_stderr,
                    ):
                        _proc.wait()
                        # Dá uma chance curta aos readers de stdout/stderr
                        # esvaziarem o pipe antes de montar o texto de
                        # entrega — proc.wait() pode retornar levemente
                        # antes do EOF do pipe ser lido por completo.
                        _reader_stdout.join(timeout=5)
                        _reader_stderr.join(timeout=5)
                        try:
                            deliver_background_completion(
                                pid=_pid, command=_cmd,
                                returncode=_proc.returncode,
                                stdout_buf=_stdout_buf, stderr_buf=_stderr_buf,
                                session_id=_session_id, started_at=_started_at,
                            )
                        except Exception:  # noqa: BLE001 — watcher nunca derruba o processo
                            logger.exception(
                                "Falha entregando resultado do PID %s (sessão %s)",
                                _pid, _session_id,
                            )

                    _th.Thread(target=_watch_and_deliver, daemon=True).start()

                return (
                    f"[run_command background] PID {pid_str}: {cmd_str}\n"
                    f"Acompanhe com process(action='poll'|'log', pid='{pid_str}'); "
                    f"encerre com process(action='kill', pid='{pid_str}')."
                )

            try:
                result = shell_runner.run(cmd_str, confirm=confirm)
            except ShellError as exc:
                raise ToolError(str(exc)) from exc

            lines = [f"$ {' '.join(result.command)}"]
            lines.append(f"exit: {result.returncode} ({result.elapsed_ms}ms)")
            if result.stdout:
                lines.append("--- stdout ---")
                lines.append(result.stdout.rstrip())
            if result.stderr:
                lines.append("--- stderr ---")
                lines.append(result.stderr.rstrip())
            if result.truncated:
                lines.append(f"[saida truncada — limite {shell_runner.max_output_bytes} bytes]")
            return "\n".join(lines)

        return _run_command

    def _execute_code(self, args: dict) -> str:
        """Executa código Python em subprocesso isolado.

        Boas práticas:
        - Subprocesso separado — não tem acesso ao estado interno do Bauer
        - Timeout configurável (padrão 30s, máx 120s)
        - Arquivo temporário limpo após execução
        - Captura stdout + stderr + exit code
        """
        import subprocess
        import sys
        import tempfile

        code = args.get("code")
        if not code:
            raise ToolError("execute_code requer 'code'.")

        # Scan de conteúdo — bloqueia padrões destrutivos mesmo no subprocesso
        denial = code_denylist_reason(code)
        if denial is not None:
            raise ToolError(
                f"execute_code: código bloqueado — contém '{denial}'. "
                "Remova o padrão perigoso ou use a tool apropriada (run_command, delete_file, etc.)."
            )

        timeout = self._coerce_int(args.get("timeout", 30), default=30, minimum=1)
        timeout = max(1, min(timeout, 120))

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, encoding="utf-8"
        ) as f:
            f.write(code)
            tmp_path = f.name

        try:
            result = run_process(
                [sys.executable, tmp_path],
                capture_output=True,
                text=True,
                encoding="utf-8",   # evita UnicodeDecodeError (cp1252) no Windows
                errors="replace",
                timeout=timeout,
                cwd=str(self.workspace),
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"Timeout: codigo excedeu {timeout}s de execucao.")
        except ProviderRetryInterrupted:
            raise
        except Exception as exc:
            raise ToolError(f"Erro ao executar codigo: {exc}")
        finally:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass

        stdout = result.stdout or ""
        stderr = result.stderr or ""
        lines = [f"exit: {result.returncode}"]
        if stdout.strip():
            lines.append("--- stdout ---")
            out = stdout
            if len(out) > 8000:
                out = out[:8000] + f"\n[... truncado — {len(stdout)} chars total]"
            lines.append(out.rstrip())
        if stderr.strip():
            lines.append("--- stderr ---")
            err = stderr
            if len(err) > 4000:
                err = err[:4000] + "\n[... truncado]"
            lines.append(err.rstrip())
        if not stdout.strip() and not stderr.strip():
            lines.append("(sem output)")

        return "\n".join(lines)

    def _resolve_delegate_agent(self, agent_name: str, task: str):
        """Resolve o AgentDef a usar em `delegate_task`.

        O pool de agents é os especialistas EMBUTIDOS no pacote (funcionam em
        qualquer cwd, não dependem de nenhum agents.yaml existir) mesclados
        com o agents.yaml do usuário (cwd > ~/.bauer/ > _bauer_home explícito
        — ver `resolve_user_agents_path`); um agent do usuário com o mesmo
        nome sobrescreve o embutido.

        Com `agent_name` explícito: busca exata no pool (None se não achar —
        nome errado não deve cair silenciosamente num especialista errado).
        Sem `agent_name`: tenta match por keyword — fallback determinístico
        para quando o modelo esquece de escolher um especialista mesmo com a
        lista disponível no system prompt.

        Retorna (AgentDef | None, matched_by_name: bool, agents_file: str) —
        o caminho do registry do usuário é devolvido (não guardado em self)
        porque múltiplas `delegate_task` podem rodar em paralelo na mesma
        thread pool (ver `_exec_action` em agent.py); estado de instância
        aqui correria risco de uma chamada ler o path resolvido por outra.

        Best-effort: registry ausente/corrompido nunca bloqueia a delegação,
        só degrada para só-embutidos (ou None se nem isso existir).
        """
        from ..agent_registry import match_agents, merged_specialist_pool, resolve_user_agents_path

        _home = getattr(self, "_bauer_home", None)
        _agents_file = str(resolve_user_agents_path(explicit=(_home / "agents.yaml") if _home else None))
        try:
            pool = merged_specialist_pool(_agents_file)
            if agent_name:
                _match = next((a for a in pool if a.name == agent_name), None)
                return _match, True, _agents_file
            return match_agents(task, pool), False, _agents_file
        except Exception:
            return None, False, _agents_file

    @contextmanager
    def _delegate_activity(self, agent_name: str, task: str) -> Iterator[None]:
        """Publish the actual delegated execution without arguments or outputs."""
        delegation_id = f"delegation-{uuid4()}"
        public_name = redact_text(agent_name).replace("\x00", "")[:160] if agent_name else "Subagente"
        agent_id = public_name if agent_name else delegation_id
        data = {
            "delegation_id": delegation_id,
            "agent_name": public_name,
            "task": redact_text(task).replace("\x00", "")[:500],
        }

        def publish(event_type: str, status: str) -> None:
            try:
                bus = getattr(self, "_event_bus", None)
                if bus is not None:
                    bus.publish(
                        event_type, run_id=self._runtime_run_id,
                        session_id=self._runtime_session_id, agent_id=agent_id,
                        status=status, data=data,
                    )
            except Exception as exc:  # noqa: BLE001 — observability cannot break delegation
                logger.debug("delegated activity event failed: %s", type(exc).__name__)

        publish("task.delegated", "delegated")
        publish("agent.started", "running")
        try:
            yield
        except BaseException as exc:
            cancelled = isinstance(exc, (KeyboardInterrupt, GeneratorExit, ProviderRetryInterrupted))
            publish("agent.cancelled" if cancelled else "agent.failed", "cancelled" if cancelled else "failed")
            raise
        else:
            publish("agent.completed", "completed")

    def _delegate_policy_payload(self, args: dict) -> dict:
        """Payload que a política `agent.delegate` avalia para `delegate_task` (sprint 69).

        "Rede" na delegação é para onde a tarefa vai, e o despacho decide isso:

        - `remote`: agente do registry com `url` → POST para outro `bauer serve`;
        - `provider`: chamada ao client LLM da sessão (o mesmo provider do turno);
        - `subprocess`: `bauer agent run-one`, que carrega o config canônico.

        O agente é resolvido do mesmo jeito que `_delegate_task` resolve, sem
        nenhum I/O de rede. `remote` só é verdadeiro quando o host do agente não
        é desta máquina. O runtime procura segredo na tarefa + contexto; a flag
        `contains_secret` do modelo só pode aumentar o risco.
        """
        from urllib.parse import urlparse

        from ..model_router import _HOSTS_LOCAIS, provider_e_local
        from ..secrets_scanner import has_secrets

        task = str(args.get("task") or "").strip()
        context = str(args.get("context") or "").strip()
        agent_name = str(args.get("agent_name", "") or "").strip()
        # Mesma normalização de `_delegate_task`: o auto-select resolve o mesmo agente.
        full_task = (f"{context}\n\n{task}".strip() if context else task).replace("\x00", "").strip()
        agent, _, _ = self._resolve_delegate_agent(agent_name, full_task[:4096])
        url = str(getattr(agent, "url", "") or "") if agent is not None else ""
        host = ""
        if url:
            dispatch = "remote"
            try:
                host = (urlparse(url).hostname or "").rstrip(".").lower()
            except ValueError:
                host = ""
        elif self._llm_client is not None:
            dispatch = "provider"
        else:
            dispatch = "subprocess"
        provider = str(getattr(self._llm_client, "_provider", "") or "") if dispatch == "provider" else ""
        payload = dict(args)
        payload.update({
            "task": task,
            "agent_name": str(getattr(agent, "name", "") or agent_name) if agent is not None else agent_name,
            "dispatch": dispatch,
            "host": host,
            "remote": dispatch == "remote" and host not in _HOSTS_LOCAIS,
            "provider": provider,
            "provider_local": bool(provider) and provider_e_local(provider),
            "contains_secret": bool(args.get("contains_secret")) or has_secrets(full_task),
        })
        return payload

    def _delegate_task(self, args: dict) -> str:
        """Delega subtarefa a sub-agente local ou remoto.

        Resolução do agente (nesta ordem):
          1. `agent_name` explícito → busca exata no registry.
          2. Sem `agent_name` → `AgentRegistry.auto_select(task)` escolhe o
             especialista com melhor overlap de palavras (best-effort).
        Com agente resolvido: `url` no registry → dispatch remoto (HTTP);
        sem `url` → especialização LOCAL — o `system` prompt do agente (e
        `model`, se definido) são aplicados na chamada ao LLM. Sem nenhum
        agente resolvido, cai no comportamento genérico (LLM direto sem
        especialização, ou subprocess).
        """
        task = args.get("task", "").strip()
        if not task:
            raise ToolError("delegate_task requer 'task'.")

        context = args.get("context", "").strip()
        agent_name = str(args.get("agent_name", "") or "").strip()
        timeout = self._coerce_int(args.get("timeout", 120), default=120, minimum=1)
        timeout = max(10, min(timeout, 600))

        full_task = f"{context}\n\n{task}".strip() if context else task
        # Sanitização: remove null bytes e limita tamanho para evitar overflow de args
        full_task = full_task.replace("\x00", "").strip()
        if len(full_task) > 4096:
            full_task = full_task[:4096]

        _ag, _matched_by_name, _agents_file = self._resolve_delegate_agent(agent_name, full_task)
        _resolved_name = agent_name if (_ag and _matched_by_name) else (_ag.name if _ag else "")

        with self._delegate_activity(_resolved_name, task):
            return self._execute_delegated_task(full_task, _ag, _resolved_name, _agents_file, timeout)

    def _execute_delegated_task(self, full_task: str, _ag: Any, _resolved_name: str, _agents_file: str, timeout: int) -> str:
        """Existing remote/local/subprocess dispatch inside activity lifecycle."""
        import subprocess

        checkpoint_execution()
        # Sprint 69: numa sessão `--local`, nenhum caminho da delegação chega a
        # um modelo fora desta máquina — remoto, client da sessão ou subprocess.
        local_only = _delegate_local_only(self)
        # ── Dispatch remoto via agent registry ────────────────────────────────
        if _ag and _ag.url:
            if local_only and not _url_is_local(_ag.url):
                raise ToolError(
                    f"delegate_task --local recusado: o agente '{_resolved_name}' fica em "
                    f"{_ag.url}, fora desta máquina. Nada foi enviado."
                )
            try:
                import httpx as _httpx

                endpoint = _ag.url.rstrip("/") + "/chat"
                _headers: dict[str, str] = {}
                if _ag.api_key:
                    _headers["X-API-Key"] = _ag.api_key
                try:
                    resp = _httpx.post(
                        endpoint,
                        json={"message": full_task},
                        headers=_headers,
                        timeout=_httpx.Timeout(connect=10.0, read=float(timeout),
                                               write=10.0, pool=5.0),
                    )
                    resp.raise_for_status()
                    checkpoint_execution()
                    return f"[agente remoto: {_resolved_name}]\n{resp.json().get('response', '')}"
                except _httpx.TimeoutException:
                    raise ToolError(
                        f"delegate_task: timeout ({timeout}s) aguardando {_resolved_name} "
                        f"em {endpoint}."
                    )
                except _httpx.HTTPStatusError as exc:
                    raise ToolError(
                        f"delegate_task: agente remoto {_resolved_name} retornou "
                        f"HTTP {exc.response.status_code}."
                    ) from exc
                except _httpx.ConnectError:
                    raise ToolError(
                        f"delegate_task: não foi possível conectar a {_resolved_name} "
                        f"em {endpoint}. Verifique se o bauer serve está rodando."
                    )
            except (ToolError, ProviderRetryInterrupted):
                raise
            except Exception:
                pass  # falha inesperada no dispatch remoto — continua com delegate local

        # Especialista LOCAL (agent resolvido, sem url): aplica o system prompt
        # dele — sem isto, "especialista" não fazia diferença nenhuma na
        # resposta, era só um rótulo.
        from ..model_selection import TURN_MODEL

        _turn = TURN_MODEL.get()
        _own = _turn.for_agent(_resolved_name) if _turn and _resolved_name else None
        _llm = _own[0] if _own else (_turn.client if _turn else self._llm_client)
        _client_ok = _llm is not None and (
            not local_only or _client_is_local(_llm))
        if _llm is not None and not _client_ok:
            logger.warning("delegate_task --local: client da sessão não é local; "
                           "usando o sub-agente verificado (run-one --local)")
        if _client_ok:
            try:
                _model = (
                    (_own[1] if _own else "")
                    or (_ag.model if _ag and _ag.model else "")
                    or (_turn.model if _turn else self._model_name)
                    or getattr(_llm, "default_model", "")
                    or ""
                )
                messages = []
                if _ag and _ag.system:
                    messages.append({"role": "system", "content": _ag.system})
                messages.append({"role": "user", "content": full_task})
                checkpoint_execution()
                chunks = []
                for chunk in _llm.chat_stream(_model, messages):
                    checkpoint_execution()
                    chunks.append(chunk)
                checkpoint_execution()
                _label = f"especialista '{_resolved_name}'" if _ag else "sub-agente"
                return f"[{_label}]\n{''.join(chunks)}"
            except ProviderRetryInterrupted:
                raise
            except Exception:
                pass  # fallback para subprocess

        # Fallback: subprocess com bauer CLI
        # nosec: shell=False (default); full_task é passado como elemento de lista,
        # não como string de shell — sem risco de injeção.
        python = _find_bauer_python(self.workspace)
        cmd = [python, "-m", "bauer.cli", "agent", "run-one", full_task]
        if _resolved_name:
            cmd += ["--agent", _resolved_name, "--agents", _agents_file]
        if local_only:
            # O run-one verifica o config ANTES de construir client e recusa
            # iniciar se ele apontar para a nuvem (também herda BAUER_LOCAL_ONLY).
            cmd.append("--local")
        try:
            result = run_process(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",   # evita UnicodeDecodeError em cp1252 no Windows
                errors="replace",   # substitui bytes inválidos por '?' em vez de explodir
                timeout=timeout,
                cwd=str(self.workspace),
            )
        except subprocess.TimeoutExpired:
            raise ToolError(
                f"delegate_task: sub-agente excedeu timeout de {timeout}s.\n"
                "Aumente 'timeout' ou quebre a tarefa em partes menores."
            )
        except FileNotFoundError:
            raise ToolError(
                "delegate_task: bauer CLI nao encontrado. "
                "Certifique-se de que o Bauer esta instalado no ambiente."
            )
        except ProviderRetryInterrupted:
            raise
        except Exception as exc:
            raise ToolError(f"delegate_task: erro ao chamar sub-agente: {exc}")

        output = (result.stdout or "").strip()
        if result.returncode != 0:
            err = (result.stderr or "").strip()
            raise ToolError(
                f"delegate_task: sub-agente falhou (exit {result.returncode}).\n"
                f"Erro: {err[:500] if err else 'sem detalhes'}"
            )

        if not output:
            return "[sub-agente] Tarefa concluida sem output."

        if len(output) > 8000:
            output = output[:8000] + f"\n[... truncado — {len(result.stdout or '')} chars]"

        return f"[sub-agente]\n{output}"
