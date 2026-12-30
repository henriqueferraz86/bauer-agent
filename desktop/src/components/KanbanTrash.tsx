import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import { errorText, kanbanUrl, type TrashCard } from "../kanban";
import KanbanSide from "./KanbanSide";

export default function KanbanTrash({ project, onClose, onChange }: { project: string; onClose: () => void; onChange: () => void }) {
  const [cards, setCards] = useState<TrashCard[] | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const load = useCallback(() => api.get<{ cards: TrashCard[] }>(kanbanUrl(project, "/trash"))
    .then((value) => setCards(value.cards)).catch((err) => setError(errorText(err))), [project]);
  useEffect(() => { void load(); }, [load]);

  async function restore(id: string) {
    setBusy(id); setError("");
    try { await api.post(kanbanUrl(project, `/trash/${encodeURIComponent(id)}/restore`), {}); onChange(); await load(); }
    catch (err) { setError(errorText(err)); }
    finally { setBusy(""); }
  }
  return (
    <KanbanSide label="Lixeira" head={<span>Lixeira</span>} onClose={onClose}>
      <div className="kanban-detail-body">
        {error && <div className="kanban-error" role="alert">{error}</div>}
        {!cards && !error && <div className="empty">Carregando…</div>}
        {cards?.length === 0 && <div className="empty">A lixeira está vazia.</div>}
        {cards?.map((card) => (
          <div className="kanban-entry line" key={card.id}>
            <span><span className="muted mono">#{card.id}</span> {card.title}<br /><span className="muted">Excluído em {new Date(card.deleted_at).toLocaleString()}</span></span>
            <button className="btn" disabled={busy !== ""} onClick={() => void restore(card.id)}>{busy === card.id ? "Recuperando…" : "Recuperar"}</button>
          </div>
        ))}
      </div>
    </KanbanSide>
  );
}
