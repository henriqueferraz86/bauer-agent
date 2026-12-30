import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { columnLabel, eventText, priorityLabel, type CardDetail } from "../kanban";
import Markdown from "./Markdown";

const when = (value: string) => {
  const date = new Date(value);
  return value && !Number.isNaN(date.getTime()) ? date.toLocaleString() : value;
};

interface Props { id: string; project: string; revision: string; onClose: () => void }

export default function KanbanCardPanel({ id, project, revision, onClose }: Props) {
  const [card, setCard] = useState<CardDetail | null>(null);
  const [error, setError] = useState("");
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => { setCard(null); closeRef.current?.focus(); }, [id]);
  useEffect(() => {
    let disposed = false;
    api.get<CardDetail>(`/api/kanban/${encodeURIComponent(id)}${project ? `?project_id=${encodeURIComponent(project)}` : ""}`)
      .then((value) => { if (!disposed) { setCard(value); setError(""); } })
      .catch((err) => { if (!disposed) setError(err instanceof Error ? err.message.replace(/^\d+: /, "") : String(err)); });
    return () => { disposed = true; };
  }, [id, project, revision]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="kanban-overlay" onClick={onClose}>
      <aside className="kanban-detail" role="dialog" aria-modal="true" aria-label={card?.title || `Card ${id}`} onClick={(event) => event.stopPropagation()}>
        <div className="kanban-detail-head">
          <span className="muted mono">#{id}</span>
          {card && <span className="tag">{columnLabel(card.status)}</span>}
          <div className="spacer" />
          <button ref={closeRef} className="btn" onClick={onClose} aria-label="Fechar card"><i className="ti ti-x" /></button>
        </div>
        {error && <div className="kanban-error" role="alert">{error}</div>}
        {!card && !error && <div className="empty">Carregando…</div>}
        {card && (
          <div className="kanban-detail-body">
            <h2>{card.title}</h2>
            <div className="row kanban-facts">
              <span className="tag">Prioridade {priorityLabel(card.priority)}</span>
              {card.assignee && <span className="tag">{card.assignee}</span>}
              {card.parent_id && <span className="tag">Depende de #{card.parent_id}</span>}
              {card.created_at && <span className="muted">Criado em {card.created_at}</span>}
            </div>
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
              {card.comments.length === 0 && <p className="muted">Nenhum comentário.</p>}
              {[...card.comments].reverse().map((comment, index) => (
                <div className="kanban-entry" key={index}>
                  <span className="muted">{[comment.author, when(comment.at)].filter(Boolean).join(" · ")}</span>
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
      </aside>
    </div>
  );
}
