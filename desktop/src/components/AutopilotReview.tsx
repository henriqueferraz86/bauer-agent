import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import { dollars, errorText } from "../kanban";
import { duration, KIND, lineClass, modelName, reviewLabel, statusLabel, taskLabel, taskTitle, type AutopilotRun, type FileDiff } from "../autopilot";
import KanbanSide from "./KanbanSide";

/** O que o autopilot mudou, arquivo por arquivo, com Aplicar e Descartar. */
export default function AutopilotReview({ id, onClose, onChange }: { id: string; onClose: () => void; onChange: () => void }) {
  const [run, setRun] = useState<AutopilotRun | null>(null);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [open, setOpen] = useState("");
  const [diff, setDiff] = useState<FileDiff | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const show = useCallback((next: AutopilotRun) => {
    setRun(next);
    setChosen(new Set(next.files.filter((file) => file.pending && !next.conflicts.includes(file.path)).map((file) => file.path)));
  }, []);
  useEffect(() => {
    api.get<AutopilotRun>(`/api/autopilot/${id}`).then(show).catch((err) => setError(errorText(err)));
  }, [id, show]);
  useEffect(() => {
    if (!open) return;
    let current = true;
    setDiff(null);
    api.get<FileDiff>(`/api/autopilot/${id}/diff?${new URLSearchParams({ path: open })}`)
      .then((value) => { if (current) setDiff(value); })
      .catch((err) => { if (current) setDiff({ path: open, kind: "", lines: [], note: errorText(err), sizes: [] }); });
    return () => { current = false; };
  }, [id, open, run]);

  async function act(path: string, body?: unknown) {
    setBusy(true); setError("");
    try { show(await api.post<AutopilotRun>(`/api/autopilot/${id}/${path}`, body)); }
    catch (err) {
      setError(errorText(err));
      // A pasta pode ter mudado com a tela aberta: mostra quais arquivos ficaram presos.
      try { show(await api.get<AutopilotRun>(`/api/autopilot/${id}`)); } catch { /* o erro acima já explica */ }
    }
    setBusy(false); onChange();
  }
  const toggle = (path: string) => setChosen((old) => {
    const next = new Set(old);
    if (!next.delete(path)) next.add(path);
    return next;
  });
  const pending = run?.review === "pending";
  const [label, color] = statusLabel(run?.status ?? "");
  return (
    <KanbanSide label="Resultado do autopilot" head={<span>Resultado do autopilot</span>} onClose={onClose}>
      <div className="kanban-detail-body autopilot-review">
        {error && <p className="autopilot-error" role="alert">{error}</p>}
        {!run ? !error && <p className="muted">Carregando…</p> : (
          <>
            <h2>{run.goal}</h2>
            <div className="row autopilot-facts">
              <span className={`tag ${color}`}>{label}</span>
              <span className="muted">{duration(run, Date.now())} · {dollars(run.usage.cost_usd ?? 0)} · {run.usage.requests ?? 0} pedidos · {run.models.map(modelName).join(", ")}</span>
            </div>
            {run.reason && <p>{run.reason.charAt(0).toUpperCase() + run.reason.slice(1)}.</p>}
            {run.partial && <p className="autopilot-warn">O trabalho parou no meio: confira se o que está aqui faz sentido sozinho.</p>}
            {run.check && <p className={run.check.ok ? "" : "autopilot-warn"}>Conferência: {run.check.ok ? "passou" : "não passou"}{run.check.command ? ` (${run.check.command})` : ""}</p>}
            {run.check?.output && <details><summary>Saída da conferência</summary><pre className="autopilot-diff">{run.check.output}</pre></details>}
            {run.tasks.length > 0 && <><h3>Tarefas</h3><ul className="autopilot-tasks">{run.tasks.map((task, index) => (
              <li key={index}>{taskTitle(task.title)}: {taskLabel(task.status)}{task.error ? `. ${task.error}` : ""}</li>))}</ul></>}
            <h3>{pending ? reviewLabel(run) : `Arquivos · ${reviewLabel(run)}`}</h3>
            {run.conflicts.length > 0 && <p className="autopilot-warn">{run.conflicts.length === 1 ? "1 arquivo mudou" : `${run.conflicts.length} arquivos mudaram`} na pasta do projeto depois da cópia. Aplicar apagaria essa mudança, então {run.conflicts.length === 1 ? "ele fica" : "eles ficam"} de fora.</p>}
            <ul className="autopilot-files">
              {run.files.map((file) => {
                const conflict = run.conflicts.includes(file.path);
                return (
                  <li key={file.path}>
                    <div className="row">
                      {pending && file.pending && <input type="checkbox" aria-label={`Aplicar ${file.path}`} checked={chosen.has(file.path)}
                        disabled={busy || conflict} onChange={() => toggle(file.path)} />}
                      <button type="button" className="autopilot-file" aria-expanded={open === file.path} onClick={() => setOpen(open === file.path ? "" : file.path)}>
                        <i className={`ti ti-chevron-${open === file.path ? "down" : "right"}`} /><span className="mono">{file.path}</span></button>
                      <span className="tag">{conflict ? "mudou no projeto" : !file.pending && run.applied.includes(file.path) ? "aplicado" : KIND[file.kind]}</span>
                    </div>
                    {open === file.path && (!diff ? <p className="muted">Carregando…</p> : <>
                      {diff.note && <p className="muted">{diff.note}</p>}
                      {diff.lines.length > 0 ? <pre className="autopilot-diff">{diff.lines.map((line, index) => <span key={index} className={lineClass(line)}>{line || " "}{"\n"}</span>)}</pre>
                        : !diff.note && <p className="muted">Arquivo vazio ou sem diferença para mostrar.</p>}
                    </>)}
                  </li>
                );
              })}
            </ul>
          </>
        )}
      </div>
      {run && pending && (
        <div className="row autopilot-actions">
          <button className="btn primary" disabled={busy || chosen.size === 0} onClick={() => void act("apply", { files: [...chosen] })}>
            {chosen.size === 0 ? "Aplicar" : chosen.size === 1 ? "Aplicar 1 arquivo" : `Aplicar ${chosen.size} arquivos`}</button>
          <button className="btn" disabled={busy} onClick={() => {
            if (window.confirm("Descartar o que ainda não foi aplicado? Não dá para desfazer. A pasta do projeto não muda.")) void act("discard");
          }}>Descartar</button>
        </div>
      )}
    </KanbanSide>
  );
}
