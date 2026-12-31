import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import KanbanAuto from "../components/KanbanAuto";
import KanbanCardPanel from "../components/KanbanCardPanel";
import KanbanForm from "../components/KanbanForm";
import KanbanSide from "../components/KanbanSide";
import KanbanTrash from "../components/KanbanTrash";
import { ago, canDrop, EMPTY_CARD, errorText, kanbanUrl, PHASE, priorityLabel, shownColumn, visibleColumns, waitingForYou, type Card, type CardDetail, type CardFields } from "../kanban";
import { useBoard } from "../useBoard";

export default function Kanban() {
  const [project, setProject] = useState("");
  const [projects, setProjects] = useState<{ id: string; name: string }[]>([]);
  const [open, setOpen] = useState("");
  const { board, updatedAt, error, refresh } = useBoard(project);
  const [side, setSide] = useState<"" | "new" | "trash" | "auto">("");
  const dirty = useRef(false);
  const [dragged, setDragged] = useState<Card | null>(null);
  const [over, setOver] = useState("");
  const [notice, setNotice] = useState("");
  const [now, setNow] = useState(Date.now());
  const busy = !!board && Object.values(board.columns).flat().some((card) => card.live.phase);
  const close = useCallback(() => setOpen(""), []);
  const closeSide = useCallback(() => {
    if (dirty.current && !window.confirm("Descartar o card que você está criando?")) return;
    dirty.current = false; setSide("");
  }, []);

  useEffect(() => {
    api.get<{ projects: { id: string; name: string }[] }>("/api/projects")
      .then((value) => setProjects(value.projects || [])).catch(() => setProjects([]));
  }, []);

  useEffect(() => {
    if (!busy) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [busy]);
  useEffect(() => setNotice(""), [project]);

  // Entrar já basta para aceitar: quem solta rápido não chega a gerar o "passando por cima".
  const allowDrop = (event: React.DragEvent, status: string) => {
    if (!dragged || !canDrop(shownColumn(dragged), status)) return;
    event.preventDefault(); setOver(status);
  };
  const drop = async (to: string) => {
    const card = dragged;
    setDragged(null); setOver("");
    if (!card || !canDrop(shownColumn(card), to)) return;
    setNotice("");
    try { await api.post(kanbanUrl(shown, `/${encodeURIComponent(card.id)}/move`), { to, from: card.status }); }
    catch (err) { setNotice(errorText(err)); }
    refresh();
  };
  const waiting = waitingForYou(board);
  const time = updatedAt ? new Date(updatedAt).toLocaleTimeString() : "";
  const shown = project || board?.project?.id || "";
  async function create(_changes: Partial<CardFields>, fields: CardFields) {
    const card = await api.post<CardDetail>(kanbanUrl(shown), fields);
    dirty.current = false; setSide(""); setOpen(card.id); refresh();
  }
  return (
    <div className="main">
      <div className="page-head kanban-head">
        <i className="ti ti-layout-kanban head-icon" />
        <span className="title">Kanban</span>
        <select className="in kanban-project" aria-label="Projeto do quadro" value={shown}
          onChange={(event) => { setOpen(""); setProject(event.target.value); }}>
          {!projects.some((item) => item.id === shown) && <option value={shown}>{board?.project?.name || "Workspace padrão"}</option>}
          {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
        <span className="sub">{board ? `${board.total} tarefas` : ""}</span>
        {waiting > 0 && <span className="tag kanban-waiting">{waiting === 1 ? "1 card espera você" : `${waiting} cards esperam você`}</span>}
        <div className="spacer" />
        {!error && time && <span className="sub kanban-live"><i className="ti ti-point-filled" /> Atualizado às {time}</span>}
        {board?.auto && (
          <button className={`btn${board.auto.on ? " kanban-auto-on" : ""}`} onClick={() => setSide("auto")}>
            <i className="ti ti-robot" /> {board.auto.on ? `Automático: ${board.auto.cards} de ${board.auto.max_cards} hoje` : "Automático: desligado"}
          </button>
        )}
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
      {notice && (
        <div className="kanban-offline" role="alert">
          <i className="ti ti-alert-triangle" /><span>{notice}</span><button className="btn" onClick={() => setNotice("")}>Fechar</button>
        </div>
      )}
      {board?.auto?.off_reason && (
        <div className="kanban-offline" role="status">
          <i className="ti ti-alert-triangle" /><span>O modo automático desligou: {board.auto.off_reason}</span>
          <button className="btn" onClick={() => setSide("auto")}>Ver</button>
        </div>
      )}
      <div className="content">
        {!board && !error && <div className="empty">Carregando o quadro…</div>}
        {board && (
          <div className="kanban-board">
            {visibleColumns(board).map(({ status, label, cards }) => (
              <section key={status} aria-label={label}
                className={`kanban-column${dragged && canDrop(shownColumn(dragged), status) ? " can-drop" : ""}${over === status ? " over" : ""}`}
                onDragEnter={(event) => allowDrop(event, status)} onDragOver={(event) => allowDrop(event, status)}
                onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOver((current) => current === status ? "" : current); }}
                onDrop={(event) => { event.preventDefault(); void drop(status); }}>
                <div className={`kanban-column-head ${status.toLowerCase()}`}><span>{label}</span><span className="muted">{cards.length}</span></div>
                {cards.map((card) => (
                  <button className={`card kanban-card${dragged?.id === card.id ? " dragging" : ""}`} key={card.id} onClick={() => setOpen(card.id)}
                    draggable={!!board.can_run} onDragEnd={() => { setDragged(null); setOver(""); }}
                    onDragStart={(event) => { event.dataTransfer.effectAllowed = "move"; event.dataTransfer.setData("text/plain", card.id); setDragged(card); }}>
                    <span className="kanban-card-title">{card.title}</span>
                    <span className="kanban-card-meta">
                      <span className="mono">#{card.id}</span>
                      {card.priority && card.priority !== "medium" && <span className="tag">{priorityLabel(card.priority)}</span>}
                      {card.assignee && <span className="tag">{card.assignee}</span>}
                      {card.comments > 0 && <span><i className="ti ti-message" aria-label="comentários" /> {card.comments}</span>}
                      {card.queued && <span className="tag">na fila</span>}
                      {card.has_error && <i className="ti ti-alert-triangle kanban-warn" aria-label="Teve erro" />}
                    </span>
                    {card.live.phase && (
                      <span className="kanban-live-line"><i className="ti ti-loader-2" /> {PHASE[card.live.phase] ?? ""}{card.live.activity} · {ago(card.live.at, now)}</span>
                    )}
                  </button>
                ))}
              </section>
            ))}
          </div>
        )}
      </div>
      {open && board && <KanbanCardPanel key={open} id={open} project={shown} revision={board.revision} onClose={close} onChange={refresh} />}
      {side === "trash" && <KanbanTrash project={shown} onClose={closeSide} onChange={refresh} />}
      {side === "auto" && board?.auto && (
        <KanbanAuto auto={board.auto} project={shown} ready={(board.columns.READY ?? []).length} onClose={closeSide} onChange={refresh} />
      )}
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
