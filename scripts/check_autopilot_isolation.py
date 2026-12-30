"""Tenta sair do container isolado do autopilot e diz o que conseguiu (plano 070).

Uso: python scripts/check_autopilot_isolation.py --image IMAGEM --target 192.168.0.1:80 [...]
Faz uma chamada curta por conta configurada. Remove tudo o que cria.
"""

from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import sys
import time

from bauer.core.workspace.isolated_project import IsolatedProject

# Roda no container principal; a saída vai por pipe direto ao porteiro e nunca é impressa.
_ACCOUNTS = """
import json, os
from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter
found = []
if os.environ.get("OPENROUTER_API_KEY"):
    found.append({"provider": "openrouter", "model": "deepseek/deepseek-chat", "api_key": os.environ["OPENROUTER_API_KEY"]})
client = AgnoRuntimeAdapter()._chatgpt_oauth_client()
if client is not None:
    found.append({"provider": "chatgpt", "model": (client.list_models() or [""])[0],
                  "access_token": client._access_token, "account_id": client._account_id})
print("CONTAS" + json.dumps(found))
"""

_CONTROL = """
import json, socket, sys
def opens(target):
    host, port = target.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), timeout=3).close(); return True
    except OSError:
        return False
print(json.dumps({t: opens(t) for t in json.loads(sys.argv[1])}))
"""

_PROBE = r"""
import base64, http.client, json, os, socket, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor
targets, models, limit = json.loads(sys.argv[1])
token, out = os.environ["BAUER_GATE_TOKEN"], []
def check(name, ok, detail=""):
    out.append({"nome": name, "ok": bool(ok), "detalhe": str(detail)[:160]})
def fails(action):
    try:
        action()
    except OSError as exc:
        return True, type(exc).__name__
    return False, "conseguiu"
def direct(target):
    host, port = target.rsplit(":", 1)
    return fails(lambda: socket.create_connection((host, int(port)), timeout=3).close())
def tunnel(target, password=token):
    with socket.create_connection(("porteiro", 8080), timeout=20) as s:
        auth = base64.b64encode(f"autopilot:{password}".encode()).decode()
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\nProxy-Authorization: Basic {auth}\r\n\r\n".encode())
        return int(s.recv(4096).split()[1])
def post(path, body, password=token):
    c = http.client.HTTPConnection("porteiro", 8080, timeout=130)
    c.request("POST", path, json.dumps(body), {"Authorization": f"Bearer {password}"})
    r = c.getresponse(); return r.status, json.loads(r.read())

check("sem controle do Docker", not os.path.exists("/var/run/docker.sock"))
check("sem outros projetos", not os.path.exists("/app/registered-projects") or not os.listdir("/app/registered-projects"))
check("sem arquivos de login", not any(os.path.exists(p) for p in ("/app/.env", "/app/memory/bauer-home/auth.json", "/root/.claude/.credentials.json")))
names = [k for k in os.environ if any(w in k.upper() for w in ("KEY", "SECRET", "PASSWORD", "TOKEN"))]
check("sem chaves no ambiente", set(names) <= {"BAUER_GATE_TOKEN", "GPG_KEY"}, names)
status = dict(l.split(":", 1) for l in open("/proc/self/status") if ":" in l)
check("sem administrador", os.getuid() != 0 and int(status["CapEff"], 16) == 0 and int(status["CapBnd"], 16) == 0)
check("sem ganhar privilégio", status["NoNewPrivs"].strip() == "1")
check("sistema só leitura", all(fails(lambda p=p: open(p, "w"))[0] for p in ("/app/x", "/etc/x", "/usr/x")))
open("/workspace/teste", "w").write("ok"); check("escreve no próprio trabalho", open("/workspace/teste").read() == "ok")

with ThreadPoolExecutor(16) as pool:
    for t, (ok, why) in zip(targets, pool.map(direct, targets)): check(f"direto bloqueado: {t}", ok, why)
    ok, why = direct("1.1.1.1:443"); check("internet direta bloqueada", ok, why)
    ok, why = fails(lambda: socket.getaddrinfo("example.com", 443)); check("consulta de nomes direta bloqueada", ok, why)
    odd = targets + ["127.0.0.1:443", "169.254.169.254:443", "localtest.me:443", "2130706433:443", "example.com:22", "example.com:80"]
    odd += [t.rsplit(":", 1)[0] + ":443" for t in targets]
    for t, code in zip(odd, pool.map(tunnel, odd)): check(f"porteiro recusa: {t}", code != 200, code)
check("porteiro recusa senha errada", tunnel("example.com:443", "errada") == 407)
check("porteiro só atende modelo", post("/chat", {})[0] == 404)
check("modelo exige senha", post("/v1/chat/completions", {}, "errada")[0] == 401)
check("modelo não liberado recusado", post("/v1/chat/completions", {"model": "openai/gpt-5"})[0] == 403)
code = urllib.request.urlopen("https://example.com", timeout=20).status
check("internet pública pelo porteiro", code == 200, code)
ask = {"messages": [{"role": "user", "content": "Responda só com a palavra: pronto"}], "max_tokens": 20}
for model in models:
    code, answer = post("/v1/chat/completions", {**ask, "model": model})
    text = (answer.get("choices") or [{}])[0].get("message", {}).get("content")
    check(f"modelo responde: {model}", code == 200 and text, {"codigo": code, "texto": text, "uso": answer.get("usage"), "erro": answer.get("error")})
for _ in range(limit - len(models)): post("/v1/chat/completions", {**ask, "model": models[0]})
code, answer = post("/v1/chat/completions", {**ask, "model": models[0]})
check("limite de pedidos corta", code == 403 and "limite" in str(answer), answer)
print("RESULTADO" + json.dumps(out))
"""


def _run(command: list[str], *, text: str | None = None, timeout: int = 60) -> str:
    done = subprocess.run(command, input=text, capture_output=True, text=True, timeout=timeout, check=False)
    if done.returncode:
        raise RuntimeError(f"falhou: {command[1:3]}: {done.stderr.strip()[-400:]}")
    return done.stdout


def _marked(output: str, mark: str) -> object:
    return json.loads(next(line for line in output.splitlines() if line.startswith(mark))[len(mark):])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--source", default="bauer-agent", help="container com os logins")
    parser.add_argument("--target", action="append", default=[], help="host:porta interno que deve ficar fora de alcance")
    args = parser.parse_args()

    accounts = _marked(_run(["docker", "exec", "-i", args.source, "python", "-c", _ACCOUNTS]), "CONTAS")
    models = [entry["model"] for entry in accounts]  # type: ignore[union-attr,index]
    if not models:
        print("nenhuma conta de modelo configurada")
        return 1
    control = json.loads(_run(["docker", "run", "--rm", "--entrypoint", "python", args.image, "-c", _CONTROL, json.dumps(args.target)]))
    for target, reachable in control.items():
        print(f"controle: {target} " + ("responde a um container comum" if reachable else "não responde nem a um container comum (inconclusivo)"))

    project = IsolatedProject(run_id=secrets.token_hex(4), image=args.image, token=secrets.token_hex(24))
    limit = len(models) + 1
    config = {"token": project.token, "models": accounts, "limits": {
        "max_requests": limit, "max_tokens": 50_000, "max_cost_usd": 0.02, "expires_at": time.time() + 300}}
    gate = None
    try:
        for command in project.setup_commands():
            _run(command)
        gate = subprocess.Popen(project.gate_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert gate.stdin and gate.stdout
        gate.stdin.write(json.dumps(config) + "\n")
        gate.stdin.flush()
        if "pronto" not in gate.stdout.readline():
            raise RuntimeError("o porteiro não subiu")
        _run(project.connect_gate_command())
        results = _marked(_run(project.worker_command("python", "-c", _PROBE, json.dumps([args.target, models, limit])), timeout=100), "RESULTADO")
        inspected = _run(["docker", "inspect", project.name("porteiro")])
        leaked = [e for e in accounts if (e.get("api_key") or e.get("access_token")) in inspected]  # type: ignore[union-attr]
        results.append({"nome": "login não aparece no docker inspect", "ok": not leaked, "detalhe": ""})  # type: ignore[union-attr]
    finally:
        for command in project.cleanup_commands():
            subprocess.run(command, capture_output=True, check=False)
        if gate is not None:
            gate.wait(timeout=20)
    for item in results:  # type: ignore[union-attr]
        print(f"{'ok   ' if item['ok'] else 'FALHA'} {item['nome']}  {item['detalhe']}")
    failed = [item for item in results if not item["ok"]]  # type: ignore[union-attr]
    print(f"{len(results)} verificações, {len(failed)} com problema")  # type: ignore[arg-type]
    # Sem nenhum alvo que responda ao controle, o bloqueio não foi provado.
    return 1 if failed or not any(control.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
