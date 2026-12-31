import { useState } from "react";
import { api } from "../api/client";
import KanbanSide from "./KanbanSide";
import { dollars, errorText, kanbanUrl, parseDollars, type AutoMode } from "../kanban";

interface Props { auto: AutoMode; project: string; ready: number; onClose: () => void; onChange: () => void }

/** Liga e desliga o modo automático do projeto e define os limites do dia. */
export default function KanbanAuto({ auto, project, ready, onClose, onChange }: Props) {
  const [cards, setCards] = useState(String(auto.max_cards));
  const [usd, setUsd] = useState(auto.max_usd.toFixed(2).replace(".", ","));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const limits = { max_cards: Number(cards), max_usd: parseDollars(usd) };
  const valid = Number.isInteger(limits.max_cards) && limits.max_cards >= 1 && limits.max_cards <= 50
    && limits.max_usd >= 0.1 && limits.max_usd <= 20;

  async function save(on: boolean) {
    setBusy(true); setError("");
    // Desligar tem de funcionar mesmo com um limite digitado errado.
    const sent = valid ? limits : { max_cards: auto.max_cards, max_usd: auto.max_usd };
    try { await api.put(kanbanUrl(project, "/auto"), { on, ...sent }); onChange(); }
    catch (err) { setError(errorText(err)); }
    setBusy(false);
  }
  return (
    <KanbanSide label="Modo automático" head={<span>Modo automático</span>} onClose={onClose}>
      <div className="kanban-detail-body">
        <p>Ligado, o Bauer executa sozinho os cards de “Pronta” deste projeto, um por vez, por ordem de prioridade.
          As mesmas aprovações continuam valendo.</p>
        <p className="muted">Hoje: {auto.cards} de {auto.max_cards} cards e {dollars(auto.usd)} de {dollars(auto.max_usd)}.
          Com assinatura, o gasto pode aparecer zerado; aí vale o limite de cards.</p>
        {auto.off_reason && <div className="kanban-error" role="status">Desligou sozinho: {auto.off_reason}</div>}
        <form className="kanban-form" onSubmit={(event) => { event.preventDefault(); void save(auto.on); }}>
          <div className="kanban-form-pair">
            <label>Cards por dia (1 a 50)<input className="in" inputMode="numeric" value={cards} onChange={(event) => setCards(event.target.value)} /></label>
            <label>Gasto por dia, em US$ (até 20)<input className="in" inputMode="decimal" value={usd} onChange={(event) => setUsd(event.target.value)} /></label>
          </div>
          {!auto.on && ready > 0 && <p>{ready === 1 ? "Há 1 card em “Pronta”: ele começa" : `Há ${ready} cards em “Pronta”: eles começam`} assim que você ligar.</p>}
          {error && <div className="kanban-error" role="alert">{error}</div>}
          <div className="row kanban-actions">
            <button type="button" className={`btn${auto.on ? "" : " primary"}`} disabled={busy || (!auto.on && !valid)} onClick={() => void save(!auto.on)}>
              {auto.on ? "Desligar" : "Ligar neste projeto"}
            </button>
            <button type="submit" className="btn" disabled={busy || !valid || (limits.max_cards === auto.max_cards && limits.max_usd === auto.max_usd)}>Salvar limites</button>
          </div>
          {auto.on && <p className="muted">Desligar não interrompe o card em execução; para isso, use Parar no card.</p>}
        </form>
      </div>
    </KanbanSide>
  );
}
