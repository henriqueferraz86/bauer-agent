"""O TASKS.md com painel e daemon mexendo ao mesmo tempo."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
import time

import pytest

from bauer.task_dispatcher import TaskDispatcher
from bauer.task_file import TaskFileLock, write_board
from bauer.workspace_manager import WorkspaceError, WorkspaceManager


def test_leitor_nunca_ve_o_quadro_vazio(tmp_path):
    wm = WorkspaceManager(tmp_path)
    for i in range(20):
        wm.add_task(f"t{i}", description="x" * 2000)
    fim, erros = threading.Event(), []

    def escreve():
        try:
            for i in range(150):
                wm.update_task_metadata("001", metadata={"attempts": i})
        except Exception as exc:
            erros.append(exc)
        finally:
            fim.set()

    t = threading.Thread(target=escreve)
    t.start()
    vistos = set()
    while not fim.is_set():
        vistos.add(len(WorkspaceManager(tmp_path).list_tasks()))
    t.join()
    assert not erros
    assert vistos == {20}


def test_processos_criando_tarefas_nao_perdem_nem_repetem_id(tmp_path):
    WorkspaceManager(tmp_path).init_project("p")
    codigo = ("import sys; from bauer.workspace_manager import WorkspaceManager as W\n"
              "w = W(sys.argv[1])\n"
              "for i in range(8): w.update_task_metadata(w.add_task(sys.argv[2]).id, metadata={'attempts': 1})")
    ps = [subprocess.Popen([sys.executable, "-c", codigo, str(tmp_path), f"p{n}"]) for n in range(3)]
    assert [p.wait(timeout=60) for p in ps] == [0, 0, 0]
    tarefas = WorkspaceManager(tmp_path).list_tasks()
    assert sorted(t.id for t in tarefas) == [f"{i:03d}" for i in range(1, 25)]
    assert all(t.metadata["attempts"] == "1" for t in tarefas)
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith((".tmp", ".lock"))] == []


def test_trava_e_a_mesma_do_dispatcher_e_reentrante(tmp_path):
    wm = WorkspaceManager(tmp_path)
    wm.add_task("a")
    trava = TaskDispatcher(tmp_path)._lock()
    with trava:
        wm.update_task_status("001", "DONE")  # mesma thread: não espera a si mesma
        assert trava.path.exists()
        t = threading.Thread(target=lambda: wm.add_task("b"))
        t.start()
        time.sleep(0.2)
        assert len(wm.list_tasks()) == 1  # outra thread espera
    t.join(timeout=10)
    assert len(wm.list_tasks()) == 2
    assert not trava.path.exists()


def test_trava_presa_da_erro_do_quadro(tmp_path, monkeypatch):
    wm = WorkspaceManager(tmp_path)
    wm.add_task("a")
    (tmp_path / "TASKS.md.lock").write_text("outro processo", encoding="utf-8")
    monkeypatch.setattr(TaskFileLock.__init__, "__defaults__", (0.1, 120.0))
    with pytest.raises(WorkspaceError, match="Timeout aguardando lock"):
        wm.add_task("b")


@pytest.mark.skipif(os.name == "nt", reason="permissões e symlink POSIX")
def test_gravacao_preserva_permissao_e_symlink(tmp_path):
    real = tmp_path / "real.md"
    real.write_text("a", encoding="utf-8")
    real.chmod(0o664)
    link = tmp_path / "TASKS.md"
    link.symlink_to(real)
    write_board(link, "b")
    assert link.is_symlink() and real.read_text(encoding="utf-8") == "b"
    assert stat.S_IMODE(real.stat().st_mode) == 0o664
