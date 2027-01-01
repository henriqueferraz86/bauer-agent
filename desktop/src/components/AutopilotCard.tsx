import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { dollars, errorText, parseDollars } from "../kanban";
import {
  duration, formProblem, modelName, reviewLabel, stageLabel, startForm, statusLabel, taskLabel, taskTitle,
  type AutopilotRun, type AutopilotView, type Form, type ModelOptions,
} from "../autopilot";
import AutopilotReview from "./AutopilotReview";

/** Autopilot do projeto: trabalha em uma cópia e só muda a pasta quando a pessoa aplica. */
export default function AutopilotCard({ project, name }: { project: string; name: string }) {
  const [view, setView] = useState<AutopilotView | null>(null);
  const [options, setOptions] = useState<ModelOptions | null>(null);
  const [form, setForm] = useState<Form | null>(null);
  const [open, setOpen] = useState(false);
  const [review, setReview] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [lost, setLost] = useState(false);
  const [now, setNow] = useState(Date.now());
  const alive = useRef(true);

  const load = useCallback(async () => {
    try {
      const next = await api.get<AutopilotView>(`/api/projects/${project}/autopilot`);
      if (alive.current) { setView(next); setLost(false); }
    } catch { if (alive.current) setLost(true); }
  }, [project]);
  const current = view?.runs.find((run) => run.status === "running");
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), current ? 2000 : 10_000);
    return () => window.clearInterval(timer);
  }, [load, !!current]);
  useEffect(() => {
    if (!current) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [!!current]);

  async function prepare() {
    setOpen(true); setError("");
    let found = options;
    if (!found) {
      try { found = await api.get<ModelOptions>("/api/autopilot/models"); }
      catch (err) { setError(errorText(err)); }
      if (!alive.current) return;
      setOptions(found);
    }
    setForm((old) => old ?? startForm(found, view?.last));
  }
  async function act(action: () => Promise<unknown>) {
    setBusy(true); setError("");
    try { await action(); await load(); return true; }
    catch (err) { if (alive.current) setError(errorText(err)); return false; }
    finally { if (alive.current) setBusy(false); }
  }
  async function start() {
    if (!form) return;
    const sent = {
      goal: form.goal, main: form.main, reserve: form.reserve, minutes: Number(form.minutes),
      max_cost_usd: parseDollars(form.usd), max_requests: Number(form.requests), check: form.check,
    };
    if (await act(() => api.post(`/api/projects/${project}/autopilot`, sent))) { setOpen(false); setForm({ ...form, goal: "" }); }
  }
  const closeReview = useCallback(() => setReview(""), []);

  if (!view) return <section className="card autopilot"><h3>Autopilot</h3><p className="muted">{lost ? "Não foi possível consultar o autopilot agora." : "Carregando…"}</p></section>;
  const waiting = view.runs.filter((run) => run.review === "pending");
  const past = view.runs.filter((run) => run !== current);
  const problem = form ? formProblem(form, parseDollars(form.usd)) : "";
  return (<>
    <section className="card autopilot" aria-label="Autopilot">
      <div className="row">
        <h3>Autopilot</h3>
        <span className={`tag ${current ? "accent" : ""}`}>{current ? stageLabel(current) : "Desligado"}</span>
        <div className="spacer" />
        {current
          ? <button className="btn" disabled={busy || current.stopping} onClick={() => void act(() => api.post(`/api/autopilot/${current.id}/stop`))}>
              <i className="ti ti-player-stop" /> {current.stopping ? "Parando…" : "Parar"}</button>
          : !open && <button className="btn primary" disabled={view.blocked || !!view.busy_elsewhere} onClick={() => void prepare()}>Ligar…</button>}
      </div>
      {lost && <p className="autopilot-warn" role="status">Sem resposta do servidor; mostrando o último estado.</p>}
      {view.blocked && <p className="autopilot-warn">O bloqueio geral do Bauer está ligado.</p>}
      {view.busy_elsewhere && <p className="muted">Há um autopilot trabalhando em {view.busy_elsewhere}. Espere ou pare aquele.</p>}
      {!current && !open && <p className="muted">Você dá uma meta e ele trabalha sozinho em uma cópia do projeto. Nada muda na pasta até você revisar e aplicar.</p>}
      {error && <p className="autopilot-error" role="alert">{error}</p>}
      {current && <Progress run={current} now={now} />}
      {open && !current && form && (
        <form className="kanban-form" onSubmit={(event) => { event.preventDefault(); void start(); }}>
          <label>Meta<textarea className="in" rows={3} maxLength={4000} value={form.goal} autoFocus
            placeholder="Ex.: criar testes para o módulo de busca" onChange={(event) => setForm({ ...form, goal: event.target.value })} /></label>
          <ModelField label="Modelo principal" value={form.main} options={options} onChange={(main) => setForm({ ...form, main })} />
          <ModelField label="Modelo reserva" value={form.reserve} options={options} optional onChange={(reserve) => setForm({ ...form, reserve })} />
          <div className="autopilot-limits">
            <label>Tempo, em minutos<input className="in" inputMode="numeric" value={form.minutes} onChange={(event) => setForm({ ...form, minutes: event.target.value })} /></label>
            <label>Gasto máximo, em US$<input className="in" inputMode="decimal" value={form.usd} onChange={(event) => setForm({ ...form, usd: event.target.value })} /></label>
            <label>Pedidos ao modelo<input className="in" inputMode="numeric" value={form.requests} onChange={(event) => setForm({ ...form, requests: event.target.value })} /></label>
          </div>
          <label>Comando para conferir o resultado (opcional)<input className="in mono" maxLength={500} placeholder="pytest -q" value={form.check} onChange={(event) => setForm({ ...form, check: event.target.value })} /></label>
          {form.main.startsWith("chatgpt:") && <p className="muted">Com a assinatura, o gasto aparece zerado; o que vale é o limite de pedidos.</p>}
          {view.secrets.length > 0 && <p className="autopilot-warn">{view.secrets.join(", ")} {view.secrets.length > 1 ? "ficam" : "fica"} fora da cópia: o que depender {view.secrets.length > 1 ? "deles" : "dele"} não vai funcionar no autopilot.</p>}
          <div className="row">
            <button type="submit" className="btn primary" disabled={busy || !!problem}>{busy ? "Ligando…" : `Ligar em ${name}`}</button>
            <button type="button" className="btn" disabled={busy} onClick={() => { setOpen(false); setError(""); }}>Cancelar</button>
            {problem && form.goal.trim() && <span className="muted">{problem}</span>}
          </div>
        </form>
      )}
      {open && !current && !form && !error && <p className="muted">Consultando os modelos…</p>}
      {waiting.length > 0 && !current && <p className="autopilot-warn">{waiting.length === 1 ? "Um resultado espera" : `${waiting.length} resultados esperam`} a sua revisão.</p>}
      {past.length > 0 && (
        <ul className="autopilot-runs">
          {past.map((run) => {
            const [label, color] = statusLabel(run.status);
            return (
              <li key={run.id}>
                <div className="autopilot-run">
                  <strong>{run.goal}</strong>
                  <div className="row autopilot-facts">
                    <span className={`tag ${color}`}>{label}</span>
                    <span className="muted">{new Date((run.started_at ?? 0) * 1000).toLocaleString()} · {duration(run, now)} · {dollars(run.usage.cost_usd ?? 0)}</span>
                  </div>
                  <span className={run.review === "pending" ? "" : "muted"}>{reviewLabel(run)}</span>
                </div>
                <button className={`btn ${run.review === "pending" ? "primary" : ""}`} onClick={() => setReview(run.id)}>{run.review === "pending" ? "Revisar" : "Ver"}</button>
              </li>
            );
          })}
        </ul>
      )}
    </section>
    {review && <AutopilotReview id={review} onClose={closeReview} onChange={() => void load()} />}
  </>);
}

function Progress({ run, now }: { run: AutopilotRun; now: number }) {
  const task = run.tasks.find((item) => item.status === "IN_PROGRESS");
  const done = run.tasks.filter((item) => item.status === "DONE").length;
  return (
    <>
      <p className="autopilot-goal">{run.goal}</p>
      <div className="autopilot-stats">
        <div><span>tempo</span><strong>{duration(run, now)}</strong><span>de {run.limits.minutes} min</span></div>
        <div><span>gasto</span><strong>{dollars(run.usage.cost_usd ?? 0)}</strong><span>de {dollars(run.limits.max_cost_usd ?? 0)}</span></div>
        <div><span>pedidos</span><strong>{run.usage.requests ?? 0}</strong><span>de {run.limits.max_requests}</span></div>
      </div>
      {run.activity && <p role="status">Última ação: {run.activity}</p>}
      {task && taskTitle(task.title) !== run.goal && <p>Tarefa atual: {taskTitle(task.title)}{run.tasks.length > 1 ? ` (${done} de ${run.tasks.length} feitas)` : ""}</p>}
      {!task && run.tasks.length > 0 && <p className="muted">{run.tasks.map((item) => `${taskTitle(item.title)}: ${taskLabel(item.status)}`).join(" · ")}</p>}
      <p className="muted">{run.models.map(modelName).join(", com reserva em ")}</p>
    </>
  );
}

const TYPED = "typed";

function ModelField({ label, value, options, optional = false, onChange }: {
  label: string; value: string; options: ModelOptions | null; optional?: boolean; onChange: (value: string) => void;
}) {
  const chatgpt = options?.chatgpt.ready ? options.chatgpt.models.map((model) => `chatgpt:${model}`) : [];
  const openrouter = options?.openrouter.ready ? options.openrouter.models.map((model) => `openrouter:${model}`) : [];
  const [typing, setTyping] = useState(false);
  const other = typing || (!!value && ![...chatgpt, ...openrouter].includes(value));
  return (
    <div className="autopilot-model">
      <label>{label}
        <select className="in" value={other ? TYPED : value} onChange={(event) => {
          const next = event.target.value;
          setTyping(next === TYPED); onChange(next === TYPED ? "openrouter:" : next);
        }}>
          {optional ? <option value="">Sem reserva</option> : !value && <option value="">Escolha</option>}
          {chatgpt.length > 0 && <optgroup label="Assinatura ChatGPT">{chatgpt.map((item) => <option key={item} value={item}>{item.slice(8)}</option>)}</optgroup>}
          <optgroup label="OpenRouter">
            {openrouter.map((item) => <option key={item} value={item}>{item.slice(11)}</option>)}
            <option value={TYPED}>Outro…</option>
          </optgroup>
        </select>
      </label>
      {other && <label>Nome do modelo na OpenRouter<input className="in mono" placeholder="empresa/modelo" value={value.replace(/^\w+:/, "")}
        onChange={(event) => onChange(`${value.startsWith("chatgpt:") ? "chatgpt" : "openrouter"}:${event.target.value.trim()}`)} /></label>}
    </div>
  );
}
