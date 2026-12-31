import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { ago, canDrop, columnLabel, COLUMNS, errorText, eventText, kanbanUrl, priorityLabel, runLabel, shownColumn, type CardDetail, type CardFields } from "../kanban";
import KanbanForm from "./KanbanForm";
import KanbanSide from "./KanbanSide";
import Markdown from "./Markdown";

const when = (value: string) => {
  const date = new Date(value);
  return value && !Number.isNaN(date.getTime()) ? date.toLocaleString() : value;
};

interface Props { id: string; project: string; revision: string; onClose: () => void; onChange: () => void }

export default function KanbanCardPanel({ id, project, revision, onClose, onChange }: Props) {
  const [card, setCard] = useState<CardDetail | null>(null);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [comment, setComment] = useState("");
  const dirty = useRef(false);
  const opened = useRef("");
  const url = useCallback((path = "", query = {}) => kanbanUrl(project, `/${encodeURIComponent(id)}${path}`, query), [id, project]);
  const load = useCallback(() => api.get<CardDetail>(url()), [url]);
  const detailing = card?.detail.status === "running";
  const live = card?.live.phase ? card.live : null;
  const watching = detailing || !!live || !!card?.queued;

  useEffect(() => {
    let disposed = false;
    const read = () => load().then((value) => { if (!disposed) { setCard(value); setError(""); } })
      .catch((err) => { if (!disposed) setError(errorText(err)); });
    void read();
    const timer = watching ? window.setInterval(read, 2000) : 0;
    return () => { disposed = true; window.clearInterval(timer); };
  }, [load, revision, watching]);

  const leave = useCallback(() => !(dirty.current || comment.trim()) || window.confirm("Descartar o que você escreveu?"), [comment]);
  const close = useCallback(() => { if (leave()) onClose(); }, [leave, onClose]);

  async function act(action: () => Promise<CardDetail | null>) {
    setBusy(true); setError("");
    try { const next = await action(); if (next) setCard(next); onChange(); return true; }
    catch (err) { setError(errorText(err)); return false; }
    finally { setBusy(false); }
  }
  async function save(changes: Partial<CardFields>, _all: CardFields, overwrite: boolean) {
    const base = overwrite ? (await load()).revision : opened.current;
    const next = await api.put<CardDetail>(url(), { ...changes, revision: base });
    dirty.current = false; setCard(next); setEditing(false); onChange();
  }
  const edit = () => { if (card) { opened.current = card.revision; dirty.current = false; setEditing(true); } };
  const remove = async () => {
    if (!card || !window.confirm(`Mandar "${card.title}" para a lixeira? Dá para recuperar depois.`)) return;
    if (await act(async () => { await api.del(url("", { revision: card.revision })); return null; })) onClose();
  };
  const send = async () => {
    if (await act(() => api.post<CardDetail>(url("/comments"), { text: comment }))) setComment("");
  };

  const run = (body: Record<string, string>) => act(() => api.post<CardDetail>(url("/run"), body));
  const move = (to: string) => card && act(() => api.post<CardDetail>(url("/move"), { to, from: card.status }));
  const decide = (action: "approve" | "deny") => act(async () => {
    await api.post(`/api/approvals/${encodeURIComponent(card?.approval?.id ?? "")}/${action}`, action === "approve" ? { scope: "once" } : undefined);
    return load();
  });
  const locked = busy || !!card?.running || detailing;

  const head = <><span className="muted mono">#{id}</span>{card && <span className="tag">{columnLabel(shownColumn(card))}</span>}</>;
  return (
    <KanbanSide label={card?.title || `Card ${id}`} head={head} onClose={close}>
        {error && <div className="kanban-error" role="alert">{error}</div>}
        {!card && !error && <div className="empty">Carregando…</div>}
        {card && editing && (
          <div className="kanban-detail-body">
            <KanbanForm initial={card} masked={card.masked} saveLabel="Salvar" onSave={save}
              onDirty={(value) => { dirty.current = value; }} onCancel={() => { dirty.current = false; setEditing(false); }} />
          </div>
        )}
        {card && !editing && (
          <div className="kanban-detail-body">
            <h2>{card.title}</h2>
            <div className="row kanban-facts">
              <span className="tag">Prioridade {priorityLabel(card.priority)}</span>
              {card.assignee && <span className="tag">{card.assignee}</span>}
              {card.parent_id && <span className="tag">Depende de #{card.parent_id}</span>}
              {card.created_at && <span className="muted">Criado em {card.created_at}</span>}
            </div>
            <div className="row kanban-actions">
              {card.can_run && !card.running && !card.queued && (
                <button className="btn primary" disabled={locked} title="O agente trabalha neste card agora, na pasta do projeto" onClick={() => void run({})}>
                  <i className="ti ti-player-play" /> {card.runs.length > 0 ? "Continuar" : "Executar"}
                </button>
              )}
              {(live || card.queued) && (
                <button className="btn" disabled={busy || live?.activity === "parando"} onClick={() => void act(() => api.post<CardDetail>(url("/stop"), {}))}>
                  <i className="ti ti-player-stop" /> {live ? "Parar" : "Tirar da fila"}
                </button>
              )}
              <button className="btn" disabled={locked} onClick={edit}><i className="ti ti-pencil" /> Editar</button>
              {card.can_detail && (
                <button className="btn" disabled={locked} title="O Bauer lê o projeto, sem alterar nada, e completa a descrição"
                  onClick={() => void act(() => api.post<CardDetail>(url("/detail"), {}))}>
                  <i className="ti ti-sparkles" /> {detailing ? "Detalhando…" : "Detalhar"}
                </button>
              )}
              <button className="btn" disabled={locked} onClick={() => void remove()}><i className="ti ti-trash" /> Excluir</button>
              <select className="in kanban-move" aria-label="Mover para" value="" disabled={locked} onChange={(event) => void move(event.target.value)}>
                <option value="">Mover para…</option>
                {COLUMNS.filter(([key]) => canDrop(shownColumn(card), key) && (card.can_run || key !== "IN_PROGRESS"))
                  .map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
            </div>
            {live && <p className="kanban-live-line" role="status"><i className="ti ti-loader-2" /> {live.phase === "detail" ? "Detalhando: " : ""}{live.activity} · {ago(live.at, Date.now())}, começou {ago(live.since, Date.now())}</p>}
            {card.running && !live && <p className="muted">Em execução fora do painel. Para editar ou excluir, espere terminar.</p>}
            {card.queued && !live && <p className="muted" role="status">Na fila. Começa quando o agente terminar o card anterior.</p>}
            {card.approval && (
              <section className="kanban-approval" role="alert">
                <h3>{card.approval.status === "pending" ? "O agente pede a sua aprovação" : "Uma ação ficou sem a sua aprovação"}</h3>
                <div>{card.approval.reason}</div>
                <pre>{card.approval.action}</pre>
                <div className="row">
                  {card.approval.status === "pending" ? <>
                    <button className="btn primary" disabled={busy} onClick={() => void decide("approve")}>Aprovar</button>
                    <button className="btn" disabled={busy} onClick={() => void decide("deny")}>Negar</button>
                  </> : <button className="btn primary" disabled={busy} onClick={() => void run({ approval_id: card.approval!.id })}>Aprovar e continuar</button>}
                </div>
              </section>
            )}
            {detailing && <p className="muted" role="status">O Bauer está lendo o projeto para completar este card. Nada é alterado no projeto.</p>}
            {card.detail.status === "failed" && <div className="kanban-error" role="alert">{card.detail.error}</div>}
            {card.last_error && <section><h3>{card.status === "BLOCKED" ? "Por que parou" : "Último erro"}</h3><pre className="kanban-error">{card.last_error}</pre></section>}
            <section>
              <h3>Descrição</h3>
              {card.description.trim() ? <Markdown text={card.description} /> : <p className="muted">Sem descrição.</p>}
            </section>
            {card.runs.length > 0 && (
              <section>
                <h3>O que o agente fez</h3>
                {card.runs.map((run, index) => (
                  <div className="kanban-entry" key={index}>
                    <span className="muted">{when(run.started_at)} · {runLabel(run.status)}</span>
                    {(run.summary || run.error) && <div>{run.summary || run.error}</div>}
                  </div>
                ))}
              </section>
            )}
            <section>
              <h3>Comentários ({card.comments.length})</h3>
              <div className="kanban-comment">
                <textarea className="in" rows={2} maxLength={4000} aria-label="Novo comentário" placeholder="Escreva um comentário" value={comment} onChange={(event) => setComment(event.target.value)} />
                <button className="btn" disabled={busy || !comment.trim()} onClick={() => void send()}>Comentar</button>
                {card.can_run && card.status === "BLOCKED" && !card.queued && (
                  <button className="btn primary" disabled={locked || !comment.trim()}
                    onClick={() => void run({ answer: comment }).then((ok) => { if (ok) setComment(""); })}>Responder e continuar</button>
                )}
              </div>
              {card.comments.length === 0 && <p className="muted">Nenhum comentário.</p>}
              {[...card.comments].reverse().map((comment, index) => (
                <div className="kanban-entry" key={index}>
                  <span className="muted">{[comment.author === "usuario" ? "você" : comment.author, when(comment.at)].filter(Boolean).join(" · ")}</span>
                  <div>{comment.text}</div>
                </div>
              ))}
            </section>
            {card.events.length > 0 && (
              <section>
                <h3>Histórico</h3>
                {card.events.map((event, index) => (
                  <div className="kanban-entry line" key={index}>
                    <span>{eventText(event)}</span><span className="muted">{when(event.at)}</span>
                  </div>
                ))}
              </section>
            )}
          </div>
        )}
    </KanbanSide>
  );
}
