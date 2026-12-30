import { useState } from "react";
import { cardFields, changedFields, errorText, isConflict, PRIORITIES, priorityLabel, type CardFields } from "../kanban";

interface Props {
  initial: CardFields; masked?: string[]; saveLabel: string;
  onSave: (changes: Partial<CardFields>, all: CardFields, overwrite: boolean) => Promise<void>;
  onCancel: () => void; onDirty: (dirty: boolean) => void;
}

export default function KanbanForm({ initial, masked = [], saveLabel, onSave, onCancel, onDirty }: Props) {
  const [before] = useState(() => cardFields(initial));
  const [form, setForm] = useState(before);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);

  const set = (key: keyof CardFields, value: string) => {
    const next = { ...form, [key]: value };
    setForm(next);
    onDirty(Object.keys(changedFields(before, next)).length > 0);
  };
  async function save(overwrite: boolean) {
    setBusy(true); setError(""); setConflict(false);
    try { await onSave(changedFields(before, form), form, overwrite); }
    catch (err) { setError(errorText(err)); setConflict(isConflict(err)); setBusy(false); }
  }

  return (
    <form className="kanban-form" onSubmit={(event) => { event.preventDefault(); void save(false); }}>
      <label>Título<input className="in" autoFocus maxLength={200} value={form.title} onChange={(event) => set("title", event.target.value)} /></label>
      <label>Descrição<textarea className="in" rows={12} maxLength={20000} value={form.description} onChange={(event) => set("description", event.target.value)} /></label>
      <div className="kanban-form-pair">
        <label>Prioridade
          <select className="in" value={form.priority} onChange={(event) => set("priority", event.target.value)}>
            {!PRIORITIES.includes(form.priority) && <option value={form.priority}>{priorityLabel(form.priority)}</option>}
            {PRIORITIES.map((value) => <option key={value} value={value}>{priorityLabel(value)}</option>)}
          </select>
        </label>
        <label>Responsável<input className="in" maxLength={80} value={form.assignee} onChange={(event) => set("assignee", event.target.value)} /></label>
      </div>
      {masked.length > 0 && <p className="muted">Há um dado sensível oculto neste card. Se você mudar esse campo, o original é trocado pelo texto que aparece aqui.</p>}
      {error && <div className="kanban-error" role="alert">{error}</div>}
      <div className="row kanban-actions">
        {conflict
          ? <button type="button" className="btn" disabled={busy} onClick={() => void save(true)}>Salvar a minha versão mesmo assim</button>
          : <button type="submit" className="btn primary" disabled={busy || !form.title.trim()}>{busy ? "Salvando…" : saveLabel}</button>}
        <button type="button" className="btn" disabled={busy} onClick={onCancel}>{conflict ? "Descartar a minha" : "Cancelar"}</button>
      </div>
    </form>
  );
}
