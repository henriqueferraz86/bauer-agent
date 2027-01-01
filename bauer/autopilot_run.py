"""Uma execução do autopilot em um projeto, dentro de um container próprio (plano 070).

Copia o projeto, liga o porteiro, roda a meta e guarda o que mudou para revisão. A
pasta original só é lida. Sem Docker com isolamento, não roda: nunca cai para o
container principal.

Quem comanda segura uma trava na pasta da execução e a entrada padrão dos containers.
Se ele cair, os containers se encerram sozinhos e ``recover_runs`` guarda o trabalho
parcial na próxima vez que o Bauer subir.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import queue
import secrets
import shutil
import socket
import subprocess
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from .core.workspace.isolated_project import LABEL, IsolatedProject

logger = logging.getLogger("bauer.autopilot_run")

MAX_FILES = 50_000
MAX_BYTES = 1024**3
MAX_MINUTES = 120
MAX_DISK_GB = 50
#: Arquivos vazios não ocupam espaço, mas esgotam o disco do mesmo jeito.
MAX_INODES = 500_000
#: Sobra que a máquina precisa ter além do limite da execução.
_FREE_DISK_GB = 2
_GB = 1024**3
#: A rede interna sem endereço do host só existe a partir daqui; antes a opção é ignorada calada.
MIN_DOCKER = 28

# Recriáveis, estado do próprio Bauer, ou lugar onde costuma haver senha (o remoto em .git/config).
_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".next", "dist", "build", "target", ".ssh", ".aws", ".gnupg",
})
_SKIP_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx")
_SKIP_NAMES = frozenset({".netrc", ".npmrc", ".pypirc", "credentials.json", "auth.json", "id_rsa", "id_ed25519",
                         "tasks.md.lock"})
_ENV_EXAMPLES = (".example", ".sample", ".template")


class AutopilotRunError(RuntimeError):
    """A execução não pôde começar ou terminar; a mensagem pode ser mostrada."""


def skipped(name: str) -> bool:
    """Caminho relativo que fica fora da cópia e do resultado."""
    parts = PurePosixPath(name).parts
    if any(part in _SKIP_DIRS or part.startswith(".bauer") for part in parts):
        return True
    last = parts[-1].lower() if parts else ""
    if last == ".env" or last.startswith(".env.") and not last.endswith(_ENV_EXAMPLES):
        return True
    return last in _SKIP_NAMES or last.endswith(_SKIP_SUFFIXES)


def project_files(root: Path) -> Iterator[tuple[str, Path]]:
    """Arquivos comuns do projeto. Atalho não é seguido: poderia apontar para fora."""
    for folder, dirs, files in os.walk(root, followlinks=False):
        base = Path(folder)
        relative = base.relative_to(root)
        dirs[:] = sorted(d for d in dirs if not skipped((relative / d).as_posix()) and not (base / d).is_symlink())
        for name in sorted(files):
            path, rel = base / name, (relative / name).as_posix()
            if not skipped(rel) and not path.is_symlink() and path.is_file():
                yield rel, path


@dataclass(frozen=True)
class RunOrder:
    project: Path
    goal: str
    models: list[dict[str, Any]] = field(repr=False)
    minutes: int = 15
    max_cost_usd: float = 0.5
    max_requests: int = 60
    max_tokens: int = 1_000_000
    tool_calls: int = 100
    check: str = ""
    disk_gb: float = 5.0

    def __post_init__(self) -> None:
        if not self.project.is_dir():
            raise AutopilotRunError("a pasta do projeto não existe")
        if not self.goal.strip() or len(self.goal) > 4000:
            raise AutopilotRunError("escreva a meta, em até 4000 caracteres")
        if not self.models:
            raise AutopilotRunError("nenhuma conta de modelo disponível")
        if not 1 <= self.minutes <= MAX_MINUTES:
            raise AutopilotRunError(f"o tempo deve ficar entre 1 e {MAX_MINUTES} minutos")
        if min(self.max_requests, self.max_tokens, self.tool_calls) < 1 or self.max_cost_usd <= 0:
            raise AutopilotRunError("os limites precisam ser maiores que zero")
        if not 0 < self.disk_gb <= MAX_DISK_GB:
            raise AutopilotRunError(f"o espaço em disco deve ficar entre 0 e {MAX_DISK_GB} GB")


class _StoredRun:
    """O que dá para fazer com uma execução guardada, mesmo sem quem a começou."""

    def __init__(self, folder: Path, box: IsolatedProject, record: dict[str, Any]) -> None:
        self.id = folder.name
        self._saving = threading.Lock()
        self.folder, self.engine, self.record, self._box = folder, box.engine, record, box

    def _keep(self, base: dict[str, str]) -> None:
        """Guarda o que mudou, inteiro ou parcial. Sem isso, parar jogaria o trabalho fora."""
        unfinished = self.record["status"] != "completed"
        try:
            self.record["changes"] = self._collect(base)
        except AutopilotRunError as exc:
            if not unfinished:
                raise
            self.record["reason"] += f"; o trabalho parcial não foi guardado: {exc}"
            return
        self.record["partial"] = unfinished and any(self.record["changes"].values())

    def _close(self, leftovers: list[str]) -> None:
        if leftovers:
            self.record.update(status="failed", reason=f"a limpeza falhou; restou: {', '.join(leftovers)}")
        self.record["finished_at"] = time.time()
        self._save()

    def _collect(self, base: dict[str, str]) -> dict[str, list[str]]:
        """Guarda só o que mudou. O conteúdo veio de quem não é confiável."""
        command = self._box.export_command()
        target = self.folder / "resultado"
        shutil.rmtree(target, ignore_errors=True)  # uma leitura anterior pode ter caído no meio
        seen: set[str] = set()
        changes: dict[str, list[str]] = {"added": [], "modified": [], "deleted": []}
        size = 0
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        timer = threading.Timer(300, proc.kill)
        timer.start()
        try:
            assert proc.stdout
            for name, data in read_archive(proc.stdout):
                size += len(data)
                if len(seen) >= MAX_FILES or size > MAX_BYTES:
                    raise AutopilotRunError("o resultado é grande demais")
                if name in seen or skipped(name):
                    continue
                seen.add(name)
                if name == _BOARD:
                    continue
                if base.get(name) == hashlib.sha256(data).hexdigest():
                    continue
                changes["modified" if name in base else "added"].append(name)
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            if proc.wait(timeout=60):
                raise AutopilotRunError("não foi possível trazer o resultado")
        except (tarfile.TarError, OSError) as exc:
            raise AutopilotRunError("o resultado veio corrompido") from exc
        finally:
            timer.cancel()
            proc.kill()
            proc.wait()
        if base and not seen:
            raise AutopilotRunError("o resultado veio vazio")
        changes["deleted"] = [name for name in base if name not in seen and name != _BOARD]
        return {kind: sorted(names) for kind, names in changes.items()}

    # ── apoio ────────────────────────────────────────────────────────────────
    def _docker(self, command: list[str]) -> str:
        done = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
        if done.returncode:
            logger.warning("docker %s: %s", command[1:3], done.stderr.strip()[-300:])
            raise AutopilotRunError("o Docker recusou a preparação do container")
        return done.stdout

    def _cleanup(self) -> list[str]:
        for command in self._box.cleanup_commands():
            try:
                subprocess.run(command, capture_output=True, check=False, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                logger.warning("autopilot cleanup step failed")
        return leftovers(self.engine, self.id)

    def _save(self) -> None:
        with self._saving:
            write_record(self.folder, self.record)


class ProjectRun(_StoredRun):
    def __init__(self, order: RunOrder, *, image: str, root: str | Path,
                 should_stop: Callable[[], bool] = lambda: False, engine: str = "docker") -> None:
        self.order, self._should_stop, self._root = order, should_stop, Path(root)
        self.id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        self._deadline = 0.0
        # Última medida do volume (bytes, itens); ``None`` se o medidor parou.
        self._disk: tuple[int, int] | None = (0, 0)
        super().__init__(
            self._root / "autopilot-runs" / self.id,
            IsolatedProject(run_id=self.id, image=image, token=secrets.token_hex(24), engine=engine), {
            "id": self.id, "image": image, "partial": False, "project": str(order.project), "goal": order.goal, "status": "running", "reason": "",
            "models": [m["model"] for m in order.models], "accounts": [f"{m.get('provider')}:{m['model']}" for m in order.models],
            "check_command": order.check, "stage": "", "started_at": time.time(), "finished_at": None,
            "limits": {"minutes": order.minutes, "max_cost_usd": order.max_cost_usd,
                       "max_requests": order.max_requests, "max_tokens": order.max_tokens, "disk_gb": order.disk_gb},
            "usage": {"requests": 0, "tokens": 0, "cost_usd": 0.0, "unknown": False},
            "tasks": [], "check": None, "changes": {"added": [], "modified": [], "deleted": []},
        })

    # ── execução ─────────────────────────────────────────────────────────────
    def run(self) -> dict[str, Any]:
        self.prepare()
        return self.execute()

    def prepare(self) -> None:
        """Confere o que impede de começar e registra a execução; erros aqui não deixam rastro."""
        recover_runs(self._root, engine=self.engine)
        ensure_isolation(self.engine)
        self.folder.mkdir(parents=True)
        if shutil.disk_usage(self.folder).free < (self.order.disk_gb + _FREE_DISK_GB) * _GB:
            self.folder.rmdir()
            raise AutopilotRunError("falta espaço livre em disco para o limite desta execução")
        self._hold = _owned(self.folder)
        self._hold.__enter__()
        self._save()

    def execute(self) -> dict[str, Any]:
        try:
            return self._run()
        finally:
            self._hold.__exit__(None, None, None)

    def _stage(self, name: str) -> None:
        self.record["stage"] = name
        self._save()

    def _run(self) -> dict[str, Any]:
        helpers: list[subprocess.Popen[str]] = []
        try:
            self._stage("copying")
            for command in self._box.setup_commands():
                self._docker(command)
            base = self._send_project()
            (self.folder / "base.json").write_text(json.dumps(base), encoding="utf-8")
            helpers.append(self._start_meter())
            self._deadline = time.time() + self.order.minutes * 60
            gate = self._start_gate()
            helpers.append(gate)
            self._docker(self._box.connect_gate_command())
            self._ensure_wanted()
            self._stage("working")
            result = self._work(gate)
            self._stage("saving")
            outcome = str(result.get("outcome"))
            self.record.update(tasks=result.get("tasks") or [], check=result.get("check"),
                               status=outcome if outcome in {"completed", "stopped"} else "failed",
                               reason=self._reason(result))
            self._keep(base)
        except AutopilotRunError as exc:
            self.record.update(status="stopped" if str(exc) == _STOPPED else "failed", reason=str(exc))
        except Exception as exc:  # noqa: BLE001 - vira desfecho; o detalhe fica no log
            logger.warning("autopilot run failed: %s", type(exc).__name__)
            self.record.update(status="failed", reason=f"falha interna ({type(exc).__name__})")
        finally:
            leftovers = self._cleanup()
            for helper in helpers:
                try:
                    helper.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    helper.kill()
            self._close(leftovers)
        return self.record

    def _stopping(self) -> bool:
        return self._should_stop() or (self.folder / _STOP_FILE).exists()

    def _ensure_wanted(self) -> None:
        if self._stopping():
            raise AutopilotRunError(_STOPPED)

    def _reason(self, result: dict[str, Any]) -> str:
        """Por que não terminou, em português; códigos internos ficam no registro."""
        if result.get("outcome") == "completed":
            return ""
        reason = str(result.get("reason") or "")[:500]
        if result.get("outcome") == "stopped":
            return reason
        closed = str(self.record["usage"].get("closed_by") or "")
        return closed or _REASONS.get(reason, reason)

    def _send_project(self) -> dict[str, str]:
        base: dict[str, str] = {}
        size = 0
        command = self._box.worker_command("python", "-P", "-m", "bauer.autopilot_worker", "copiar")
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            assert proc.stdin
            try:
                with tarfile.open(fileobj=proc.stdin, mode="w|") as archive:
                    for name, path in project_files(self.order.project):
                        if len(base) % 100 == 0:
                            self._ensure_wanted()
                        data = path.read_bytes()
                        size += len(data)
                        if len(base) >= MAX_FILES or size > MAX_BYTES:
                            raise AutopilotRunError("o projeto é grande demais para a cópia")
                        info = tarfile.TarInfo(name)
                        info.size, info.mode = len(data), 0o755 if os.access(path, os.X_OK) else 0o644
                        archive.addfile(info, _Bytes(data))
                        base[name] = hashlib.sha256(data).hexdigest()
                proc.stdin.close()
            except AutopilotRunError:
                proc.kill()
                raise
            except OSError as exc:
                proc.kill()
                raise AutopilotRunError("a cópia do projeto foi interrompida") from exc
            if proc.wait(timeout=300):
                raise AutopilotRunError("o container não conseguiu receber a cópia")
        return base

    def _start_gate(self) -> subprocess.Popen[str]:
        order = self.order
        gate = subprocess.Popen(self._box.gate_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        assert gate.stdin and gate.stdout
        gate.stdin.write(json.dumps({"token": self._box.token, "models": order.models, "limits": {
            "max_requests": order.max_requests, "max_tokens": order.max_tokens,
            "max_cost_usd": order.max_cost_usd, "expires_at": self._deadline}}) + "\n")
        gate.stdin.flush()
        ready: queue.Queue[bool] = queue.Queue()

        def read() -> None:
            assert gate.stdout
            for line in gate.stdout:
                if line.startswith("porteiro pronto"):
                    ready.put(True)
                elif line.startswith("SALDO"):
                    # Do porteiro, não do trabalho: é o único número de gasto confiável.
                    # Salvo na hora: se quem comanda cair, o gasto até ali não se perde.
                    self.record["usage"] = json.loads(line[len("SALDO"):])
                    self._save()
            ready.put(False)

        threading.Thread(target=read, name="autopilot-gate", daemon=True).start()
        try:
            if ready.get(timeout=60):
                return gate
        except queue.Empty:
            pass
        gate.kill()
        raise AutopilotRunError("o porteiro não subiu")

    def _kill_worker(self, proc: subprocess.Popen[str]) -> None:
        """Insiste até sair: o pedido se perde se o container ainda estiver nascendo."""
        for _ in range(30):
            subprocess.run([self.engine, "kill", self._box.name("trabalho")], capture_output=True, check=False, timeout=60)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
                return
        raise AutopilotRunError("o container não encerrou")

    def _start_meter(self) -> subprocess.Popen[str]:
        meter = subprocess.Popen(self._box.meter_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)

        def read() -> None:
            assert meter.stdout
            for line in meter.stdout:
                size, _, items = line.strip().partition(" ")
                if size.isdigit() and items.isdigit():
                    self._disk = int(size), int(items)
            self._disk = None

        threading.Thread(target=read, name="autopilot-meter", daemon=True).start()
        return meter

    def _disk_problem(self) -> str:
        measured = self._disk
        if measured is None:
            return "a medição do disco parou"
        if measured[0] > self.order.disk_gb * _GB:
            return f"limite de disco atingido ({self.order.disk_gb:g} GB)"
        return "limite de arquivos atingido" if measured[1] > MAX_INODES else ""

    def _follow_board(self, log: Path, at: int) -> int:
        """Lê só o que o container escreveu desde a última vez e guarda o último quadro."""
        from .autopilot_worker import BOARD_MARK

        with log.open("rb") as source:
            source.seek(at)
            data = source.read(1024**2)
        end = data.rfind(b"\n") + 1
        if not end:
            # Linha maior que a leitura não é quadro: passa adiante.
            return at + len(data) if len(data) == 1024**2 else at
        mark = BOARD_MARK.encode()
        boards = [board for line in data[:end].splitlines() if line.startswith(mark)
                  and (board := _board(line[len(mark):])) is not None]
        if boards:
            self.record["tasks"] = boards[-1]
            self._save()
        return at + end

    def _work(self, gate: subprocess.Popen[str]) -> dict[str, Any]:
        from .autopilot_worker import CHECK_SECONDS, RESULT_MARK

        order = self.order
        command = self._box.worker_command("python", "-P", "-m", "bauer.autopilot_worker", "executar")
        log = self.folder / "trabalho.log"
        with log.open("w+", encoding="utf-8", errors="replace") as output:
            proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT, text=True)
            assert proc.stdin
            proc.stdin.write(json.dumps({"goal": order.goal, "model": order.models[0]["model"], "minutes": order.minutes,
                                         "tool_calls": order.tool_calls, "check": order.check}) + "\n")
            proc.stdin.flush()  # fica aberta: se ela fechar, o container entende que ficou sem dono
            limit = self._deadline + 60 + (CHECK_SECONDS if order.check.strip() else 0)
            seen = 0
            while proc.poll() is None:
                problem = _STOPPED if self._stopping() else "tempo esgotado" if time.time() > limit else ""
                problem = problem or ("o porteiro parou" if gate.poll() is not None else "") or self._disk_problem()
                problem = problem or ("o registro da execução cresceu demais" if log.stat().st_size > 50 * 1024**2 else "")
                seen = self._follow_board(log, seen)
                if problem:
                    self._kill_worker(proc)
                    return {"outcome": "stopped" if problem == _STOPPED else "failed", "reason": problem}
                time.sleep(0.5)
            with contextlib.suppress(OSError):
                proc.stdin.close()
            output.seek(0)
            lines = [line for line in output if line.startswith(RESULT_MARK)]
        if proc.returncode or not lines:
            return {"outcome": "failed", "reason": "o autopilot terminou sem resultado"}
        try:
            result = json.loads(lines[-1][len(RESULT_MARK):])
        except ValueError:
            result = None
        return result if isinstance(result, dict) else {"outcome": "failed", "reason": "resultado ilegível"}


def _board(line: bytes) -> list[dict[str, str]] | None:
    """Quadro anunciado pelo container; formato estranho é ignorado."""
    try:
        tasks = json.loads(line)
        return [{"title": str(task["title"])[:200], "status": str(task["status"])[:20]} for task in tasks[:50]]
    except (ValueError, KeyError, TypeError):
        return None


_STOPPED = "parado pelo operador"
_STOP_FILE = "parar"
# O quadro interno reescreve este arquivo; parado no meio, ele não volta ao que era.
_BOARD = "TASKS.md"
_REASONS = {
    "task_blocked_or_missing": "a tarefa ficou travada; veja o detalhe dela",
    "mission_task_failed": "a tarefa falhou; veja o detalhe dela",
}


def write_record(folder: Path, record: dict[str, Any]) -> None:
    temporary = folder / "run.json.tmp"
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(folder / "run.json")


class _Bytes:
    """Leitura mínima para o ``tarfile``, sem copiar o conteúdo."""

    def __init__(self, data: bytes) -> None:
        self._view, self._at = memoryview(data), 0

    def read(self, size: int = -1) -> bytes:
        end = len(self._view) if size < 0 else self._at + size
        piece = bytes(self._view[self._at:end])
        self._at += len(piece)
        return piece


def read_archive(stream: BinaryIO | Any) -> Iterator[tuple[str, bytes]]:
    """Arquivos comuns com caminho relativo e sem ``..``; atalhos e dispositivos ficam de fora."""
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            safe = path.parts and not path.is_absolute() and ".." not in path.parts and "\\" not in member.name
            if not member.isreg() or not safe or "\0" in member.name:
                continue
            if member.size > MAX_BYTES:
                raise AutopilotRunError("o resultado é grande demais")
            source = archive.extractfile(member)
            if source is not None:
                yield path.as_posix(), source.read()


def leftovers(engine: str = "docker", run_id: str = "") -> list[str]:
    """Containers, volumes e redes do autopilot que ainda existem."""
    label = f"label={LABEL}" + (f"={run_id}" if run_id else "")
    found: list[str] = []
    for command, shown in ((["ps", "-a"], "{{.Names}}"), (["volume", "ls"], "{{.Name}}"), (["network", "ls"], "{{.Name}}")):
        try:
            done = subprocess.run([engine, *command, "--filter", label, "--format", shown], capture_output=True,
                                  text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ["estado desconhecido"] * 3
        found += done.stdout.split() if done.returncode == 0 else ["estado desconhecido"]
    return found


def ensure_isolation(engine: str = "docker") -> None:
    try:
        done = subprocess.run([engine, "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True,
                              timeout=20, check=False)
        version = int(done.stdout.strip().split(".")[0]) if done.returncode == 0 else 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        version = 0
    if version < MIN_DOCKER:
        raise AutopilotRunError(f"o isolamento não está disponível (Docker {MIN_DOCKER} ou mais novo); o autopilot não liga sem ele")
    if busy := leftovers(engine):
        raise AutopilotRunError(f"já existe um autopilot em andamento ou restos dele: {', '.join(busy[:3])}")


def current_image() -> str:
    """Imagem deste container: o autopilot roda na mesma versão do Bauer que o comanda."""
    found = os.environ.get("BAUER_AUTOPILOT_IMAGE", "")
    if not found and Path("/.dockerenv").exists():
        done = subprocess.run(["docker", "inspect", socket.gethostname(), "--format", "{{.Config.Image}}"],
                              capture_output=True, text=True, timeout=20, check=False)
        found = done.stdout.strip() if done.returncode == 0 else ""
    return found


def model_accounts(config: Any, wanted: list[str], *, minutes: int) -> list[dict[str, Any]]:
    """Contas do operador para o porteiro, na ordem pedida. Ex.: ``chatgpt:gpt-6-luna``."""
    accounts: list[dict[str, Any]] = []
    for item in wanted:
        provider, _, model = item.partition(":")
        if not model:
            raise AutopilotRunError("informe o modelo como chatgpt:MODELO ou openrouter:MODELO")
        if provider == "openrouter":
            key = os.environ.get("OPENROUTER_API_KEY", "") or str(getattr(getattr(config, "openrouter", None), "api_key", "") or "")
            if not key:
                raise AutopilotRunError("falta a chave do OpenRouter")
            accounts.append({"provider": "openrouter", "model": model, "api_key": key})
        elif provider == "chatgpt":
            from .auth import AuthManager

            manager = AuthManager()
            token = manager.store.load("openai")
            # O container não renova o login; ele precisa valer até o fim.
            if token and token.expires_at and token.expires_at < time.time() + (minutes + 5) * 60 and token.refresh_token:
                token = manager.refresh("openai") or token
            if not token or token.api_key or not token.access_token or (
                    token.expires_at and token.expires_at < time.time() + (minutes + 5) * 60):
                raise AutopilotRunError("o login do ChatGPT falta ou vence antes do fim; entre de novo no painel")
            accounts.append({"provider": "chatgpt", "model": model, "access_token": token.access_token,
                             "account_id": token.extra.get("chatgpt_account_id") or ""})
        else:
            raise AutopilotRunError("o porteiro só atende chatgpt e openrouter")
    return accounts


@contextlib.contextmanager
def _owned(folder: Path) -> Iterator[bool]:
    """Trava de quem comanda a execução; ``False`` se outro processo a segura.

    O sistema solta a trava quando o processo morre. Fora do POSIX não dá para saber,
    e a execução de outro nunca é tomada.
    """
    if os.name != "posix":
        yield not (folder / "dono").exists()
        return
    import fcntl

    with (folder / "dono").open("a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def recover_runs(root: str | Path, *, engine: str = "docker") -> list[dict[str, Any]]:
    """Encerra execuções cujo dono sumiu, guardando o que já tinham mudado."""
    recovered = []
    for path in sorted((Path(root) / "autopilot-runs").glob("*/run.json")):
        if _status(path) != "running":
            continue
        with _owned(path.parent) as mine:
            # Relido com a trava: outro processo pode ter acabado de encerrar.
            if not mine or _status(path) != "running":
                continue
            try:
                recovered.append(_recover(path, engine))
                logger.warning("autopilot run %s recovered after its owner died", path.parent.name)
            except Exception as exc:  # noqa: BLE001 - uma execução ruim não segura as outras
                logger.warning("autopilot run %s not recovered: %s", path.parent.name, type(exc).__name__)
    return recovered


def _recover(path: Path, engine: str) -> dict[str, Any]:
    record = json.loads(path.read_text(encoding="utf-8"))
    if leftovers(engine, path.parent.name) == ["estado desconhecido"] * 3:
        raise AutopilotRunError("o Docker não respondeu")
    run = _StoredRun(path.parent, IsolatedProject(run_id=path.parent.name, image=str(record["image"]), token="0",
                                                  engine=engine), record)
    for command in run._box.kill_commands():
        subprocess.run(command, capture_output=True, check=False, timeout=60)
    record.update(status="interrupted", reason="o Bauer caiu ou reiniciou no meio da execução")
    base = path.parent / "base.json"
    # Sem conferir, o Docker criaria um volume vazio e tudo pareceria apagado.
    if base.exists() and subprocess.run(run._box.volume_exists_command(), capture_output=True, check=False,
                                        timeout=60).returncode == 0:
        run._keep(json.loads(base.read_text(encoding="utf-8")))
    run._close(run._cleanup())
    return record


def _status(path: Path) -> str:
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("status") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def request_stop(root: str | Path, run_id: str = "") -> list[str]:
    """Pede a parada de uma execução, ou de todas; devolve as que ainda estavam em andamento."""
    asked = []
    for path in sorted((Path(root) / "autopilot-runs").glob("*/run.json")):
        if _status(path) == "running" and run_id in ("", path.parent.name):
            (path.parent / _STOP_FILE).touch()
            asked.append(path.parent.name)
    return asked


def list_runs(root: str | Path) -> list[dict[str, Any]]:
    found = []
    for path in sorted((Path(root) / "autopilot-runs").glob("*/run.json"), reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("status") == "running" and (path.parent / _STOP_FILE).exists():
                record["stopping"] = True
            found.append(record)
        except (OSError, ValueError):
            logger.debug("autopilot run unreadable: %s", path.parent.name)
    return found
