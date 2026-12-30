import { useEffect, useRef, type ReactNode } from "react";

/** Painel lateral do quadro: fecha com Esc, clique fora ou no X. */
export default function KanbanSide({ label, head, children, onClose }: { label: string; head: ReactNode; children: ReactNode; onClose: () => void }) {
  const closeRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    // Formulário aberto já põe o cursor no título.
    if (!closeRef.current?.closest("aside")?.contains(document.activeElement)) closeRef.current?.focus();
  }, []);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="kanban-overlay" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <aside className="kanban-detail" role="dialog" aria-modal="true" aria-label={label}>
        <div className="kanban-detail-head">
          {head}
          <div className="spacer" />
          <button ref={closeRef} className="btn" onClick={onClose} aria-label="Fechar"><i className="ti ti-x" /></button>
        </div>
        {children}
      </aside>
    </div>
  );
}
