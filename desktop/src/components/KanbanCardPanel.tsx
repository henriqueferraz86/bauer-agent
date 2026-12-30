import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { columnLabel, errorText, eventText, kanbanUrl, priorityLabel, type CardDetail, type CardFields } from "../kanban";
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

  useEffect(() => {
    let disposed = false;
    const read = () => load().then((value) => { if (!disposed) { setCard(value); setError(""); } })
      .catch((err) => { if (!disposed) setError(errorText(err)); });
    void read();
    const timer = detailing ? window.setInterval(read, 2000) : 0;
    return () => { disposed = true; window.clearInterval(timer); };
  }, [load, revision, detailing]);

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

  const head = <><span className="muted mono">#{id}</span>{card && <span className="tag">{columnLabel(card.status)}</span>}</>;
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
              <button className="btn" disabled={busy || card.running || detailing} onClick={edit}><i className="ti ti-pencil" /> Editar</button>
              {card.can_detail && (
                <button className="btn" disabled={busy || card.running || detailing} title="O Bauer lê o projeto, sem alterar nada, e completa a descrição"
                  onClick={() => void act(() => api.post<CardDetail>(url("/detail"), {}))}>
                  <i className="ti ti-sparkles" /> {detailing ? "Detalhando…" : "Detalhar"}
                </button>
              )}
              <button className="btn" disabled={busy || card.running || detailing} onClick={() => void remove()}><i className="ti ti-trash" /> Excluir</button>
            </div>
            {card.running && <p className="muted">Em execução. Para editar ou excluir, pare a execução antes.</p>}
            {detailing && <p className="muted" role="status">O Bauer está lendo o projeto para completar este card. Nada é alterado no projeto.</p>}
            {card.detail.status === "failed" && <div className="kanban-error" role="alert">{card.detail.error}</div>}
            {card.last_error && <section><h3>Último erro</h3><pre className="kanban-error">{card.last_error}</pre></section>}
            <section>
              <h3>Descrição</h3>
              {card.description.trim() ? <Markdown text={card.description} /> : <p className="muted">Sem descrição.</p>}
            </section>
            {card.runs.length > 0 && (
              <section>
                <h3>O que o agente fez</h3>
                {card.runs.map((run, index) => (
                  <div className="kanban-entry" key={index}>
                    <span className="muted">{when(run.started_at)} · {run.status}</span>
                    {(run.summary || run.error) && <div>{run.error || run.summary}</div>}
                  </div>
                ))}
              </section>
            )}
            <section>
              <h3>Comentários ({card.comments.length})</h3>
              <div className="kanban-comment">
                <textarea className="in" rows={2} maxLength={4000} aria-label="Novo comentário" placeholder="Escreva um comentário" value={comment} onChange={(event) => setComment(event.target.value)} />
                <button className="btn" disabled={busy || !comment.trim()} onClick={() => void send()}>Comentar</button>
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
