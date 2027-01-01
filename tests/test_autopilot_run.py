"""Plano 070, fase 1: a execução em container, vista de fora e com um Docker de mentira."""

from __future__ import annotations

import io
import json
import sys
import tarfile
import threading
import time
from types import SimpleNamespace

import pytest

from bauer import autopilot_run as ar
from bauer.autopilot_gate import (
    GateLimits, GateRefusal, ModelGate, NotCharged, as_stream, gate_from_config, openrouter_upstream,
)
from bauer.autopilot_worker import copy_in, copy_out, run_check, write_config

SECRET = "sk-chave-do-operador"


@pytest.mark.parametrize("name", [
    ".env", "a/.env.local", ".git/config", "x/node_modules/a.js", ".bauer_runtime/goals.db", "certs/site.pem", ".ssh/id", "auth.json",
])
def test_secrets_and_rebuildable_folders_stay_out(name):
    assert ar.skipped(name)


@pytest.mark.parametrize("name", [".env.example", "src/environment.py", "README.md", ".github/workflows/ci.yml"])
def test_project_files_go_in(name):
    assert not ar.skipped(name)


def _tar(*members):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, kind in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            else:
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                archive.addfile(info)
    data.seek(0)
    return data


def test_hostile_result_cannot_leave_the_folder():
    data = _tar(("ok.txt", "file"), ("../fora", "file"), ("/abs", "file"), ("a/../../b", "file"), ("c\\..\\d", "file"), ("link", "link"))
    assert list(ar.read_archive(data)) == [("ok.txt", b"x")]


def test_copy_goes_and_comes_back_without_links(tmp_path):
    source, target = tmp_path / "a", tmp_path / "b"
    (source / "sub").mkdir(parents=True)
    (source / "sub/x.txt").write_text("oi")
    (source / ".env").write_text("SENHA")
    try:
        (source / "atalho").symlink_to("/etc")
    except OSError:
        pass  # Windows sem permissão para atalhos
    data = io.BytesIO()
    copy_out(data, source)
    data.seek(0)
    assert copy_in(data, target) == 1
    assert [p.name for p in target.rglob("*") if p.is_file()] == ["x.txt"]


def test_check_reports_success_and_failure(tmp_path):
    assert run_check("", tmp_path) is None
    assert run_check("comando-que-nao-existe", tmp_path)["ok"] is False


def test_worker_config_has_only_the_run_password(tmp_path):
    from bauer.config_loader import load_config

    order = {"goal": "x", "model": "m", "minutes": 5, "tool_calls": 9}
    write_config(tmp_path / "c.yaml", order, gate_url="http://porteiro:8080/v1", token="senha")
    config = load_config(tmp_path / "c.yaml")
    assert (config.openai.host, config.openai.api_key) == ("http://porteiro:8080", "senha")
    assert config.autopilot.enabled and config.autopilot.max_minutes == 5


# ── porteiro ─────────────────────────────────────────────────────────────────
def _gate(main, spare=None, *, prepaid=True):
    models = {"p": main, **({"r": spare} if spare else {})}
    seen = []
    gate = ModelGate("t", models, GateLimits(5, 1000, 1.0, 1000.0), clock=lambda: 1.0,
                     reserve={"p": "r"} if spare else {}, prepaid=frozenset({"p"} if prepaid else ()), on_balance=seen.append)
    return gate, seen


def _broken(body, model):
    raise RuntimeError(SECRET)


def _good(body, model):
    return {"model": model, "choices": [{"message": {"content": "oi"}}], "usage": {"total_tokens": 7, "cost": 0.01}}


def test_reserve_answers_when_the_subscription_fails():
    gate, seen = _gate(_broken, _good)
    assert gate.complete({"model": "p"})["model"] == "r"
    assert seen[-1] == {"requests": 2, "tokens": 7, "cost_usd": 0.01, "unknown": False}


def test_subscription_failure_without_reserve_does_not_end_the_run():
    gate, seen = _gate(_broken)
    with pytest.raises(GateRefusal, match="falhou") as error:
        gate.complete({"model": "p"})
    assert SECRET not in error.value.reason and seen[-1]["unknown"] is False
    gate.models["p"] = _good
    assert gate.complete({"model": "p"})["usage"]["total_tokens"] == 7


def test_paid_failure_ends_the_run_even_with_reserve():
    gate, _ = _gate(_broken, _good, prepaid=False)
    with pytest.raises(GateRefusal, match="gasto desconhecido"):
        gate.complete({"model": "p"})


def test_reserve_answers_directly_while_the_main_model_rests():
    now, asked = [1.0], []

    def main(body, model):
        asked.append(now[0])
        raise NotCharged("503")

    gate, _ = _gate(main, _good, prepaid=False)
    gate.clock, gate.limits.max_requests = (lambda: now[0]), 50
    for moment in (1.0, 2.0, 60.0, 62.0, 170.0, 183.0):
        now[0] = moment
        assert gate.complete({"model": "p"})["model"] == "r"
    # 60 s de descanso, depois 120: três pedidos ao principal em vez de seis.
    assert asked == [1.0, 62.0, 183.0] and gate.requests == 9 and not gate.usage_unknown
    gate.models["p"], now[0] = _good, 500.0
    assert gate.complete({"model": "p"})["model"] == "p" and gate._failures == 0


@pytest.mark.parametrize("error, charged", [("status", False), ("connect", False), ("read", True)])
def test_only_an_answer_that_may_have_started_is_charged(monkeypatch, error, charged):
    import httpx

    request = httpx.Request("POST", "https://x")

    def post(*_a, **_k):
        if error == "status":
            return httpx.Response(503, request=request)
        raise httpx.ConnectError(SECRET) if error == "connect" else httpx.ReadTimeout(SECRET)

    monkeypatch.setattr(httpx, "post", post)
    gate, _ = _gate(openrouter_upstream(SECRET), prepaid=False)
    with pytest.raises(GateRefusal):
        gate.complete({"model": "p"})
    assert gate.usage_unknown is charged


def test_stream_carries_text_tools_and_usage():
    call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    answer = {"model": "m", "choices": [{"message": {"content": None, "tool_calls": [call]}, "finish_reason": "tool_calls"}],
              "usage": {"total_tokens": 3}}
    lines = [x[6:] for x in as_stream(answer).decode().split("\n\n") if x]
    parts = [json.loads(x) for x in lines[:-1]]
    assert lines[-1] == "[DONE]"
    assert parts[0]["choices"][0]["delta"]["tool_calls"] == [{**call, "index": 0}]
    assert parts[1]["choices"][0]["finish_reason"] == "tool_calls" and parts[-1]["usage"] == {"total_tokens": 3}


def test_second_account_is_the_reserve():
    gate = gate_from_config({"token": "t", "limits": {"max_requests": 1, "max_tokens": 1, "max_cost_usd": 1, "expires_at": 1},
                             "models": [{"provider": "chatgpt", "model": "a", "access_token": "x"},
                                        {"provider": "openrouter", "model": "b", "api_key": "y"}]})
    assert gate.reserve == {"a": "b"} and gate.prepaid == {"a"}


# ── execução completa ────────────────────────────────────────────────────────
_ENGINE = r'''#!PYTHON
import json, os, pathlib, signal, sys, time
home = pathlib.Path(__file__).parent; box = home / "caixa"; args = sys.argv[1:]
with (home / "comandos.log").open("a") as f: f.write(json.dumps(args) + "\n")
mode = (home / "modo").read_text() if (home / "modo").exists() else ""
if args[0] == "version": print("20.1" if mode == "velho" else "29.0"); sys.exit()
if args[0] in ("ps", "volume", "network") and "--filter" in args:
    run = "=" in args[args.index("--filter") + 1].split("bauer.autopilot", 1)[1]
    if args[0] == "ps" and (mode == "ocupado" or mode == "sobra" and run): print("bauer-auto-x")
    sys.exit()
if args[0] in ("rm", "kill"):
    for pid in home.glob("pid-*"):
        try: os.kill(int(pid.read_text()), signal.SIGKILL)
        except OSError: pass
        pid.unlink()
    sys.exit()
if args[0] != "run": sys.exit(1 if mode == "recusa" else 0)
if any("du -s" in a for a in args):
    (home / "pid-medidor").write_text(str(os.getpid())); print("9999999999 5" if mode == "cheio" else "1000 5", flush=True)
    sys.stdin.read(); sys.exit()
if "bauer.autopilot_gate" in args:
    (home / "pid-porteiro").write_text(str(os.getpid())); (home / "contas").write_text(sys.stdin.readline())
    print("porteiro pronto", flush=True)
    print('SALDO{"requests": 2, "tokens": 9, "cost_usd": 0.02, "unknown": false}', flush=True)
    time.sleep(60)
if "bauer.autopilot_worker" in args:
    sys.path.insert(0, "REPO")
    from bauer.autopilot_worker import copy_in, copy_out
    if args[-1] == "copiar": copy_in(sys.stdin.buffer, box)
    elif args[-1] == "exportar": copy_out(sys.stdout.buffer, box)
    else:
        (home / "pid-trabalho").write_text(str(os.getpid())); (home / "ordem").write_text(sys.stdin.readline())
        if mode in ("lento", "cheio", "dono"):
            (box / "a.txt").write_text("pela metade"); (box / "TASKS.md").write_text("quadro interno")
            if mode == "dono": sys.stdin.read(); sys.exit(75)
            time.sleep(60)
        if mode == "morre": sys.exit(3)
        if mode == "quadro":
            print('QUADRO[{"title": "fazer", "status": "IN_PROGRESS"}]\nQUADRO{"x": 1', flush=True); time.sleep(60)
        (box / "a.txt").write_text("novo"); (box / "b.txt").unlink(); (box / "c.txt").write_text("c"); (box / ".env").write_text("x")
        print('RESULTADO{"outcome": "completed", "reason": "", "tasks": [], "check": null}')
'''


@pytest.fixture
def world(tmp_path):
    if sys.platform == "win32":
        pytest.skip("o Docker de mentira é um script POSIX")
    from pathlib import Path

    home, project = tmp_path / "docker", tmp_path / "projeto"
    home.mkdir()
    project.mkdir()
    for name in ("a.txt", "b.txt", "igual.txt"):
        (project / name).write_text(name)
    (project / ".env").write_text("SENHA")
    engine = home / "docker"
    engine.write_text(_ENGINE.replace("PYTHON", sys.executable, 1).replace("REPO", str(Path(ar.__file__).parents[1])))
    engine.chmod(0o755)
    order = ar.RunOrder(project, "meta", [{"provider": "openrouter", "model": "m", "api_key": SECRET}])

    def run(mode="", **kw):
        (home / "modo").write_text(mode)
        return ar.ProjectRun(order, image="bauer:x", root=tmp_path / "rt", engine=str(engine), **kw)

    return SimpleNamespace(run=run, home=home, project=project, order=order)


def test_result_is_kept_for_review_and_the_project_is_untouched(world):
    before = {p.name: p.read_text() for p in world.project.iterdir()}
    run = world.run()
    record = run.run()
    assert record["status"] == "completed", record
    assert record["changes"] == {"added": ["c.txt"], "modified": ["a.txt"], "deleted": ["b.txt"]}
    assert (run.folder / "resultado/a.txt").read_text() == "novo" and not (run.folder / "resultado/.env").exists()
    assert {p.name: p.read_text() for p in world.project.iterdir()} == before
    assert record["usage"]["cost_usd"] == 0.02 and ar.list_runs(run.folder.parents[1])[0]["id"] == run.id


def test_login_reaches_only_the_gate(world):
    run = world.run()
    run.run()
    assert SECRET in (world.home / "contas").read_text()
    saved = "".join(p.read_text() for p in run.folder.rglob("*") if p.is_file())
    assert SECRET not in (world.home / "comandos.log").read_text() + (world.home / "ordem").read_text() + saved


def test_operator_stop_ends_the_container(world):
    stop = threading.Event()
    threading.Timer(1.5, stop.set).start()
    started = time.monotonic()
    record = world.run("lento", should_stop=stop.is_set).run()
    assert (record["status"], record["reason"]) == ("stopped", "parado pelo operador") and time.monotonic() - started < 20
    assert not list(world.home.glob("pid-*"))
    assert record["partial"] and record["changes"] == {"added": [], "modified": ["a.txt"], "deleted": []}


def test_stop_file_and_full_disk_keep_the_partial_work(world):
    run = world.run("lento")
    timer = threading.Timer(1.0, lambda: ar.request_stop(run.folder.parents[1], run.id))
    timer.start()
    assert run.run()["status"] == "stopped" and ar.request_stop(run.folder.parents[1]) == []
    record = world.run("cheio").run()
    assert record["status"] == "failed" and "limite de disco" in record["reason"] and record["partial"]
    assert record["changes"]["modified"] == ["a.txt"]


def test_current_task_is_told_while_it_works(world):
    run = world.run("quadro")
    worker = threading.Thread(target=run.run)
    worker.start()
    try:
        for _ in range(200):
            if (shown := ar.list_runs(run.folder.parents[1])) and shown[0]["tasks"]:
                break
            time.sleep(0.05)
        assert shown[0]["tasks"] == [{"title": "fazer", "status": "IN_PROGRESS"}] and shown[0]["stage"] == "working"
    finally:
        ar.request_stop(run.folder.parents[1], run.id)
        worker.join(30)


@pytest.mark.parametrize("line", [b"{", b"5", b'[{"title": 1}]', b'{"title": "x"}'])
def test_strange_board_is_ignored(line):
    assert ar._board(line) is None


def test_stop_before_the_work_never_starts_it(world):
    record = world.run(should_stop=lambda: True).run()
    assert record["status"] == "stopped" and not (world.home / "ordem").exists()


def test_run_without_owner_is_closed_with_its_partial_work(world):
    import os
    import signal
    import subprocess

    code = ("import sys; from pathlib import Path; from bauer import autopilot_run as ar\n"
            "o=ar.RunOrder(Path(sys.argv[1]),'meta',[{'provider':'openrouter','model':'m','api_key':'k'}])\n"
            "ar.ProjectRun(o,image='bauer:x',root=sys.argv[2],engine=sys.argv[3]).run()")
    (world.home / "modo").write_text("dono")
    root = world.project.parent / "rt"
    owner = subprocess.Popen([sys.executable, "-c", code, str(world.project), str(root), str(world.home / "docker")])
    try:
        end = time.monotonic() + 30
        while not (world.home / "ordem").exists() or not (world.home / "caixa/TASKS.md").exists():
            assert time.monotonic() < end
            time.sleep(0.05)
        engine = str(world.home / "docker")
        assert ar.recover_runs(root, engine=engine) == []  # o dono está vivo
        os.kill(owner.pid, signal.SIGKILL)
        owner.wait(10)
        [record] = ar.recover_runs(root, engine=engine)
    finally:
        owner.kill()
    assert (record["status"], record["partial"], record["changes"]["modified"]) == ("interrupted", True, ["a.txt"])
    assert record["usage"]["cost_usd"] == 0.02  # o gasto até a queda
    assert "caiu ou reiniciou" in record["reason"] and ar.recover_runs(root, engine=engine) == []
    assert ar.list_runs(root)[0]["finished_at"]


def test_lost_volume_is_not_taken_for_deleted_files(world):
    folder = world.project.parent / "rt/autopilot-runs/20260101-000000-abc123"
    folder.mkdir(parents=True)
    (folder / "base.json").write_text('{"a.txt": "x"}')
    (folder / "run.json").write_text(json.dumps({"id": folder.name, "status": "running", "image": "bauer:x", "changes": {}}))
    (world.home / "modo").write_text("recusa")
    [record] = ar.recover_runs(folder.parents[1], engine=str(world.home / "docker"))
    assert record["status"] == "interrupted" and record["changes"] == {}


def test_container_ends_when_the_operator_is_gone():
    import subprocess

    code = "from bauer.autopilot_worker import end_with_operator as e; import time; e(); print('ok', flush=True); time.sleep({})"
    proc = subprocess.Popen([sys.executable, "-c", code.format(30)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdout.readline().strip() == b"ok" and proc.poll() is None
    proc.stdin.close()
    assert proc.wait(10) == 75
    # Terminar o trabalho com a entrada ainda aberta é a saída normal.
    done = subprocess.Popen([sys.executable, "-c", code.format(0)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert done.wait(10) == 0
    done.stdin.close()


@pytest.mark.parametrize("mode, reason", [("morre", "sem resultado"), ("recusa", "recusou"), ("sobra", "limpeza falhou")])
def test_failures_are_told_and_cleaned(world, mode, reason):
    record = world.run(mode).run()
    assert record["status"] == "failed" and reason in record["reason"]
    assert not list(world.home.glob("pid-*"))


@pytest.mark.parametrize("mode, reason", [("velho", "isolamento"), ("ocupado", "em andamento")])
def test_does_not_start_without_isolation_or_with_another_running(world, mode, reason):
    with pytest.raises(ar.AutopilotRunError, match=reason):
        world.run(mode).run()
    assert '"run"' not in (world.home / "comandos.log").read_text()


@pytest.mark.parametrize("change", [{"goal": " "}, {"models": []}, {"minutes": 0}, {"minutes": 999}, {"disk_gb": 0}, {"disk_gb": 999}, {"max_cost_usd": 0}])
def test_bad_orders_are_refused(tmp_path, change):
    with pytest.raises(ar.AutopilotRunError):
        ar.RunOrder(**{"project": tmp_path, "goal": "x", "models": [{"model": "m"}], **change})


def test_login_that_expires_before_the_end_is_refused(monkeypatch):
    import bauer.auth as auth

    token = SimpleNamespace(expires_at=time.time() + 60, refresh_token="", api_key="", access_token="x", extra={})
    monkeypatch.setattr(auth, "AuthManager", lambda: SimpleNamespace(store=SimpleNamespace(load=lambda _: token)))
    with pytest.raises(ar.AutopilotRunError, match="vence"):
        ar.model_accounts(None, ["chatgpt:m"], minutes=15)
    token.expires_at = time.time() + 7200
    assert ar.model_accounts(None, ["chatgpt:m"], minutes=15)[0]["access_token"] == "x"
    for wrong in ("m", "claude:m"):
        with pytest.raises(ar.AutopilotRunError):
            ar.model_accounts(None, [wrong], minutes=15)


def test_limit_that_closed_the_gate_is_the_reason_shown(tmp_path):
    seen = []
    gate = _limited_gate(seen)
    gate.complete({"model": "p"})
    with pytest.raises(GateRefusal):
        gate.complete({"model": "p"})
    assert seen[0].get("closed_by") is None and seen[-1]["closed_by"] == "limite de pedidos atingido"
    run = ar.ProjectRun(ar.RunOrder(tmp_path, "meta", [{"model": "p"}]), image="x", root=tmp_path / "rt")
    assert run._reason({"outcome": "failed", "reason": "mission_task_failed"}) == "a tarefa falhou; veja o detalhe dela"
    run.record["usage"] = seen[-1]
    assert run._reason({"outcome": "failed", "reason": "task_blocked_or_missing"}) == "limite de pedidos atingido"
    assert run._reason({"outcome": "completed", "reason": ""}) == ""


def _limited_gate(seen):
    return ModelGate(token="t", models={"p": lambda body, model: {"choices": [], "usage": {"total_tokens": 7, "cost": 0.01}}},
                     limits=GateLimits(max_requests=1, max_tokens=100, max_cost_usd=1, expires_at=9e12), on_balance=seen.append)
