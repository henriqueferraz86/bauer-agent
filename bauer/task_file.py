"""Trava e gravação do ``TASKS.md``, comuns ao painel, à CLI e ao dispatcher."""

from __future__ import annotations

import os
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path

_held = threading.local()


class TaskFileLock:
    """Small cross-process lock using O_EXCL; works on Windows and POSIX.

    Reentrante por thread: o dispatcher segura a trava e chama o workspace
    manager, que a pede de novo.
    """

    error: type[Exception] = TimeoutError

    def __init__(self, path: Path, timeout_s: float = 10.0, stale_s: float = 120.0):
        self.path = path
        self.timeout_s = timeout_s
        self.stale_s = stale_s

    def __enter__(self) -> "TaskFileLock":
        depth = self._depths()
        key = str(self.path)
        if depth.get(key, 0) == 0:
            self._acquire()
        depth[key] = depth.get(key, 0) + 1
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        depth = self._depths()
        key = str(self.path)
        depth[key] -= 1
        if depth[key] == 0:
            del depth[key]
            self.path.unlink(missing_ok=True)

    @staticmethod
    def _depths() -> dict[str, int]:
        if not hasattr(_held, "depths"):
            _held.depths = {}
        return _held.depths

    def _acquire(self) -> None:
        deadline = time.time() + self.timeout_s
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = f"pid={os.getpid()} host={socket.gethostname()} at={int(time.time())}\n"
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except (FileExistsError, PermissionError) as exc:
                # No Windows, um arquivo sendo apagado responde "acesso negado".
                if isinstance(exc, PermissionError) and os.name != "nt":
                    raise
                if self._is_stale():
                    try:
                        self.path.unlink()
                        continue
                    except OSError:
                        pass
                if time.time() >= deadline:
                    raise self.error(f"Timeout aguardando lock: {self.path}") from exc
                time.sleep(0.05)
                continue
            try:
                os.write(fd, payload.encode("utf-8", errors="replace"))
            finally:
                os.close(fd)
            return

    def _is_stale(self) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return False
        return age > self.stale_s


def read_board(path: Path) -> str:
    for attempt in range(100):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            # No Windows a leitura é recusada no instante da troca.
            if os.name != "nt" or attempt == 99:
                raise
            time.sleep(0.02)
    raise AssertionError("inalcançável")


def write_board(path: Path, text: str) -> None:
    """Troca o conteúdo de uma vez: quem lê vê o quadro antigo ou o novo.

    ``Path.write_text`` esvazia o arquivo antes de escrever, e um leitor nesse
    instante conclui que o quadro não tem tarefas.
    """
    target = path.resolve()
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        # mkstemp cria 0600; o quadro pode ser lido por outro usuário.
        if target.exists():
            os.chmod(tmp, stat.S_IMODE(target.stat().st_mode))
        elif os.name != "nt":
            os.chmod(tmp, 0o644)
        for attempt in range(100):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                # No Windows a troca falha enquanto alguém lê o arquivo.
                if os.name != "nt" or attempt == 99:
                    raise
                time.sleep(0.02)
    finally:
        tmp.unlink(missing_ok=True)
