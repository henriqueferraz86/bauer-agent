import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import KanbanCardPanel from "../components/KanbanCardPanel";
import KanbanForm from "../components/KanbanForm";
import KanbanSide from "../components/KanbanSide";
import KanbanTrash from "../components/KanbanTrash";
import { EMPTY_CARD, kanbanUrl, priorityLabel, visibleColumns, type CardDetail, type CardFields } from "../kanban";
import { useBoard } from "../useBoard";

export default function Kanban() {
  const [project, setProject] = useState("");
  const [projects, setProjects] = useState<{ id: string; name: string }[]>([]);
  const [open, setOpen] = useState("");
  const { board, updatedAt, error, refresh } = useBoard(project);
  const [side, setSide] = useState<"" | "new" | "trash">("");
  const dirty = useRef(false);
  const close = useCallback(() => setOpen(""), []);
  const closeSide = useCallback(() => {
    if (dirty.current && !window.confirm("Descartar o card que você está criando?")) return;
    dirty.current = false; setSide("");
  }, []);

  useEffect(() => {
    api.get<{ projects: { id: string; name: string }[] }>("/api/projects")
      .then((value) => setProjects(value.projects || [])).catch(() => setProjects([]));
  }, []);

  const time = updatedAt ? new Date(updatedAt).toLocaleTimeString() : "";
  const shown = project || board?.project?.id || "";
  async function create(_changes: Partial<CardFields>, fields: CardFields) {
    const card = await api.post<CardDetail>(kanbanUrl(shown), fields);
    dirty.current = false; setSide(""); setOpen(card.id); refresh();
  }
  return (
    <div className="main">
      <div className="page-head">
        <i className="ti ti-layout-kanban head-icon" />
        <span className="title">Kanban</span>
        <select className="in kanban-project" aria-label="Projeto do quadro" value={shown}
          onChange={(event) => { setOpen(""); setProject(event.target.value); }}>
          {!projects.some((item) => item.id === shown) && <option value={shown}>{board?.project?.name || "Workspace padrão"}</option>}
          {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
        <span className="sub">{board ? `${board.total} tarefas` : ""}</span>
        <div className="spacer" />
        {!error && time && <span className="sub kanban-live"><i className="ti ti-point-filled" /> Atualizado às {time}</span>}
        <button className="btn" disabled={!board} onClick={() => setSide("trash")}><i className="ti ti-trash" /> Lixeira</button>
        <button className="btn primary" disabled={!board} onClick={() => setSide("new")}><i className="ti ti-plus" /> Novo card</button>
      </div>
      {error && (
        <div className="kanban-offline" role="status">
          <i className="ti ti-alert-triangle" />
          <span>{time ? `Sem atualização. Este é o quadro das ${time}; tentando de novo…` : "Não foi possível abrir o quadro. Tentando de novo…"}</span>
          <button className="btn" onClick={refresh}>Tentar agora</button>
        </div>
      )}
      <div className="content">
        {!board && !error && <div className="empty">Carregando o quadro…</div>}
        {board && (
          <div className="kanban-board">
            {visibleColumns(board).map(({ status, label, cards }) => (
              <section className="kanban-column" key={status} aria-label={label}>
                <div className={`kanban-column-head ${status.toLowerCase()}`}><span>{label}</span><span className="muted">{cards.length}</span></div>
                {cards.map((card) => (
                  <button className="card kanban-card" key={card.id} onClick={() => setOpen(card.id)}>
                    <span className="kanban-card-title">{card.title}</span>
                    <span className="kanban-card-meta">
                      <span className="mono">#{card.id}</span>
                      {card.priority && card.priority !== "medium" && <span className="tag">{priorityLabel(card.priority)}</span>}
                      {card.assignee && <span className="tag">{card.assignee}</span>}
                      {card.comments > 0 && <span><i className="ti ti-message" aria-label="comentários" /> {card.comments}</span>}
                      {card.has_error && <i className="ti ti-alert-triangle kanban-warn" aria-label="Teve erro" />}
                    </span>
                  </button>
                ))}
              </section>
            ))}
          </div>
        )}
      </div>
      {open && board && <KanbanCardPanel key={open} id={open} project={shown} revision={board.revision} onClose={close} onChange={refresh} />}
      {side === "trash" && <KanbanTrash project={shown} onClose={closeSide} onChange={refresh} />}
      {side === "new" && (
        <KanbanSide label="Novo card" head={<span>Novo card</span>} onClose={closeSide}>
          <div className="kanban-detail-body">
            <KanbanForm initial={EMPTY_CARD} saveLabel="Criar card" onSave={create} onCancel={closeSide} onDirty={(value) => { dirty.current = value; }} />
          </div>
        </KanbanSide>
      )}
    </div>
  );
}
