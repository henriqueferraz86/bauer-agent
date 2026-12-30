import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api/client";
import {
  buildSchedule, filterRuns, runLabel, scheduleLabel,
  type RunFilter, type ScheduledTask, type ScheduledTasksData,
} from "../scheduledTasks";

const WEEK = [["mon", "seg"], ["tue", "ter"], ["wed", "qua"], ["thu", "qui"], ["fri", "sex"], ["sat", "sáb"], ["sun", "dom"]];
const when = (value?: string) => value ? new Date(value).toLocaleString() : "—";

export default function ScheduledTasks() {
  const navigate = useNavigate();
  const [data, setData] = useState<ScheduledTasksData | null>(null);
  const [projects, setProjects] = useState<{ id: string; name: string }[]>([]);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState<RunFilter>("all");
  const [open, setOpen] = useState("");
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState("");
  const [prompt, setPrompt] = useState("");
  const [project, setProject] = useState("");
  const [kind, setKind] = useState("daily");
  const [time, setTime] = useState("09:00");
  const [days, setDays] = useState<string[]>(["mon"]);
  const [date, setDate] = useState("");
  const [hours, setHours] = useState("2");

  const load = () => api.get<ScheduledTasksData>("/api/scheduled-tasks")
    .then(setData).catch((err) => setError(String(err)));

  useEffect(() => {
    load();
    api.get<{ projects: { id: string; name: string }[] }>("/api/projects")
      .then((value) => setProjects(value.projects || [])).catch(() => setProjects([]));
    const timer = window.setInterval(load, 5000);
    return () => window.clearInterval(timer);
  }, []);

  async function act(action: () => Promise<unknown>): Promise<boolean> {
    setBusy(true); setError("");
    try { await action(); await load(); return true; }
    catch (err) { setError(err instanceof Error ? err.message : String(err)); return false; }
    finally { setBusy(false); }
  }

  const schedule = buildSchedule(kind, time, days, date, hours);
  const ready = name.trim() && prompt.trim() && schedule && !busy;

  async function create() {
    const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (await act(() => api.post("/api/scheduled-tasks", { name, prompt, schedule, project, timezone }))) {
      setName(""); setPrompt("");
    }
  }
  const remove = (task: ScheduledTask) => {
    if (window.confirm(`Excluir a tarefa "${task.name}" e o histórico dela?`)) void act(() => api.del(`/api/scheduled-tasks/${task.id}`));
  };

  return (
    <>
      {error && <div className="card" role="alert" style={{ color: "var(--bauer-bad)", marginBottom: 12 }}>{error}</div>}
      {data && !data.active && <div className="card" style={{ marginBottom: 12 }}>O agendador está parado: nada será executado no horário.</div>}
      {data?.blocked && <div className="card" style={{ marginBottom: 12 }}>O bloqueio geral está ligado: nada será executado até ele ser desligado.</div>}

      <div className="section-label">Nova tarefa agendada</div>
      <div className="card" style={{ marginBottom: 16 }}>
        <div className="row" style={{ flexWrap: "wrap" }}>
          <input className="in" style={{ flex: "1 1 200px" }} aria-label="Nome da tarefa" value={name}
            onChange={(e) => setName(e.target.value)} placeholder="Nome (ex.: Resumo da manhã)" />
          <select className="in" style={{ width: 190 }} aria-label="Projeto" value={project} onChange={(e) => setProject(e.target.value)}>
            <option value="">sem projeto</option>
            {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
          <select className="in" style={{ width: 150 }} aria-label="Frequência" value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="daily">todo dia</option><option value="weekly">dias da semana</option>
            <option value="every">a cada N horas</option><option value="once">uma vez</option>
          </select>
          {kind === "once" && <input className="in" style={{ width: 150 }} type="date" aria-label="Data" value={date} onChange={(e) => setDate(e.target.value)} />}
          {kind === "every"
            ? <input className="in" style={{ width: 80 }} type="number" min="1" aria-label="Horas" value={hours} onChange={(e) => setHours(e.target.value)} />
            : <input className="in" style={{ width: 110 }} type="time" aria-label="Horário" value={time} onChange={(e) => setTime(e.target.value)} />}
        </div>
        {kind === "weekly" && <div className="row" style={{ marginTop: 8, flexWrap: "wrap" }}>
          {WEEK.map(([id, label]) => <label className="muted" key={id}><input type="checkbox" checked={days.includes(id)}
            onChange={(e) => setDays(WEEK.map(([day]) => day).filter((day) => day === id ? e.target.checked : days.includes(day)))} /> {label}</label>)}
        </div>}
        <textarea className="in" style={{ width: "100%", marginTop: 8, minHeight: 64 }} aria-label="O que fazer" value={prompt}
          onChange={(e) => setPrompt(e.target.value)} placeholder="O que o Bauer deve fazer a cada execução" />
        <div className="row" style={{ marginTop: 8, justifyContent: "space-between" }}>
          <span className="muted" style={{ fontSize: 11 }}>Também dá para pedir no chat. Ação sensível espera a sua decisão em Aprovações.</span>
          <button className="btn primary" onClick={create} disabled={!ready}><i className="ti ti-plus" /> Agendar</button>
        </div>
      </div>

      <div className="row" style={{ justifyContent: "space-between" }}>
        <div className="section-label">Tarefas agendadas ({data?.tasks.length || 0})</div>
        <select className="in" style={{ width: 190 }} aria-label="Filtrar execuções" value={filter} onChange={(e) => setFilter(e.target.value as RunFilter)}>
          <option value="all">todas as execuções</option><option value="completed">só sucesso</option><option value="failed">só falhas</option>
        </select>
      </div>
      {!data?.tasks.length && <div className="empty">{data ? "Nenhuma tarefa agendada." : "Carregando."}</div>}
      {data?.tasks.map((task) => {
        const runs = filterRuns(task.runs, filter);
        return (
          <div className="card" key={task.id} style={{ marginBottom: 10 }}>
            <div className="row" style={{ flexWrap: "wrap" }}>
              <div style={{ flex: "1 1 260px" }}>
                <div>{task.name}</div>
                <div className="muted" style={{ fontSize: 11 }}>{scheduleLabel(task)}{task.timezone ? ` (${task.timezone})` : ""} · próxima: {when(task.next_run_at)}</div>
              </div>
              <span className="tag">{task.project ? task.project.name : "sem projeto"}</span>
              <span className={"tag" + (task.status === "active" ? " green" : "")}>{{ active: "ativa", paused: "pausada", completed: "concluída" }[task.status] || task.status}</span>
              <span className="tag">{task.run_count - task.fail_count} ok · {task.fail_count} falha(s)</span>
              <button className="btn" disabled={busy} onClick={() => act(() => api.post(`/api/scheduled-tasks/${task.id}/run`))}><i className="ti ti-player-play" /> Rodar agora</button>
              {task.status !== "completed" && <button className="btn" disabled={busy}
                onClick={() => act(() => api.post(`/api/scheduled-tasks/${task.id}/${task.status === "active" ? "pause" : "resume"}`))}>
                {task.status === "active" ? "Pausar" : "Retomar"}</button>}
              <button className="btn danger" disabled={busy} onClick={() => remove(task)}><i className="ti ti-trash" /> Excluir</button>
            </div>
            {task.paused_reason && <div style={{ color: "var(--bauer-bad)", marginTop: 6 }}>{task.paused_reason}</div>}
            <div className="muted" style={{ marginTop: 6, whiteSpace: "pre-wrap" }}>{task.prompt}</div>
            <div className="section-label" style={{ marginTop: 10 }}>Últimas execuções</div>
            {!runs.length && <div className="muted">{task.runs.length ? "Nenhuma com este filtro." : "Ainda não rodou."}</div>}
            {runs.map((run) => {
              const [label, tone] = runLabel(run.status);
              return (
                <div className="list-item" key={run.id}>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="muted">{when(run.started_at)}{run.manual ? " · manual" : ""}{run.finished_at ? ` · terminou ${when(run.finished_at)}` : ""}</div>
                    {run.error && <div style={{ color: run.status === "failed" ? "var(--bauer-bad)" : undefined }}>{run.error}</div>}
                    {open === run.id && <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{run.answer}</div>}
                  </div>
                  <span className={"tag" + tone}>{label}</span>
                  {run.status === "waiting_approval" && <button className="btn" onClick={() => navigate("/approvals")}>Decidir</button>}
                  {run.answer && <button className="btn" onClick={() => setOpen(open === run.id ? "" : run.id)}>{open === run.id ? "Fechar" : "Ver resposta"}</button>}
                </div>
              );
            })}
          </div>
        );
      })}
    </>
  );
}
