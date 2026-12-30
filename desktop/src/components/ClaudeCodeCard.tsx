import { useEffect, useState } from "react";
import { api } from "../api/client";
import { openClaudeLogin, type ClaudeCodeStatus } from "../claudeCode";

export default function ClaudeCodeCard() {
  const [state, setState] = useState<ClaudeCodeStatus | null>(null);
  const [loginUrl, setLoginUrl] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");

  async function load() {
    setState(await api.get<ClaudeCodeStatus>("/api/auth/claude-code/status"));
  }
  useEffect(() => { load().catch(() => undefined); }, []);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setMsg("");
    try {
      await action();
    } catch (error) {
      setMsg(String(error));
      await load().catch(() => undefined);
    } finally {
      setBusy(false);
    }
  }

  const connect = () => run(async () => {
    setLoginUrl(await openClaudeLogin(
      () => api.post<{ authorization_url: string }>("/api/auth/claude-code/start"),
      () => window.open("about:blank", "bauer-claude-login", "popup,width=560,height=760"),
    ));
  });

  const submit = () => run(async () => {
    const value = code;
    setCode("");
    const next = await api.post<ClaudeCodeStatus>("/api/auth/claude-code/code", { code: value });
    setState(next);
    setLoginUrl("");
    if (next.connected) setMsg("Conectado. Abra uma conversa nova e peça para usar o Claude Code.");
  });

  const cancel = () => run(async () => {
    await api.post("/api/auth/claude-code/cancel");
    setLoginUrl("");
    setCode("");
    await load();
  });

  const disconnect = () => run(async () => {
    await api.post("/api/auth/claude-code/logout");
    await load();
    setMsg("Claude Code desconectado.");
  });

  const missing = state !== null && !state.installed;

  return (
    <div className="card" style={{ marginBottom: 16 }}>
      <div className="row" style={{ justifyContent: "space-between", alignItems: "flex-start" }}>
        <div style={{ flex: 1 }}>
          <div className="muted" style={{ fontSize: 11, marginBottom: 6 }}>CLAUDE CODE</div>
          <div>
            {missing ? "O Claude Code não está instalado neste servidor"
              : state?.connected ? "Claude Code conectado" : "Conecte o Claude Code pelo navegador"}
          </div>
          <div className="muted" style={{ fontSize: 11, marginTop: 4, maxWidth: 720 }}>
            O login é feito pelo Claude Code oficial; o Bauer não guarda sua senha nem o acesso.
            Ele só lê a pasta de trabalho, pede sua aprovação a cada tarefa e usa os limites da sua assinatura.
          </div>
          {state?.connected && (
            <div className="tag green" style={{ marginTop: 8, display: "inline-block" }}>
              ativo{state.plan ? ` · plano ${state.plan}` : ""}
            </div>
          )}
        </div>
        {state?.connected ? (
          <button className="btn danger" onClick={disconnect} disabled={busy}>
            <i className="ti ti-unlink" /> Desconectar
          </button>
        ) : !loginUrl && (
          <button className="btn primary" onClick={connect} disabled={busy || missing || state === null}>
            <i className={busy ? "ti ti-loader-2 spin" : "ti ti-robot"} /> Conectar Claude Code
          </button>
        )}
      </div>
      {loginUrl && !state?.connected && (
        <form style={{ marginTop: 12 }} onSubmit={(e) => { e.preventDefault(); void submit(); }}>
          <label htmlFor="claude-code" style={{ fontSize: 12 }}>
            Autorize na janela que abriu (ou <a href={loginUrl} target="_blank" rel="noreferrer">abra o link</a>) e cole aqui o código mostrado:
          </label>
          <div className="row" style={{ gap: 8, marginTop: 6 }}>
            <input id="claude-code" className="input" type="password" autoComplete="off" style={{ flex: 1 }}
              value={code} onChange={(e) => setCode(e.target.value)} />
            <button className="btn primary" type="submit" disabled={busy || !code.trim()}>
              {busy ? "Conectando…" : "Concluir"}
            </button>
            <button className="btn" type="button" onClick={cancel} disabled={busy}>Cancelar</button>
          </div>
        </form>
      )}
      {(msg || state?.error) && (
        <div className="muted" role="status" style={{ fontSize: 11, marginTop: 8 }}>{msg || state?.error}</div>
      )}
    </div>
  );
}
