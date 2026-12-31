/** Regras do quadro que não dependem da tela. */

export interface Card {
  id: string; title: string; status: string; priority: string; assignee: string; comments: number; has_error: boolean;
  moved_at: string; queued: boolean; live: Live;
}
/** O que o agente está fazendo no card; vazio quando ele não está em execução aqui. */
export interface Live { phase?: "detail" | "running" | "review"; activity?: string; since?: string; at?: string; run_id?: string }
export interface CardApproval { id: string; status: "pending" | "expired"; tool: string; reason: string; action: string }
export interface Board {
  columns: Record<string, Card[]>; total: number; revision: string; can_run: boolean; auto: AutoMode | null; project: { id: string; name: string } | null;
}
/** Modo automático do projeto: limites e uso do dia. */
export interface AutoMode { on: boolean; max_cards: number; max_usd: number; off_reason: string; cards: number; usd: number }
export interface CardDetail {
  id: string; title: string; status: string; description: string; priority: string; assignee: string;
  parent_id: string; spec_id: string; created_at: string; last_error: string;
  revision: string; masked: string[]; running: boolean; can_detail: boolean; can_run: boolean; queued: boolean; live: Live; approval: CardApproval | null;
  detail: { status: "" | "running" | "failed"; since: string; error: string };
  comments: { at: string; author: string; text: string }[];
  events: { at: string; type: string; actor: string; from: string; to: string; message: string }[];
  runs: { status: string; started_at: string; finished_at: string; summary: string; error: string }[];
}

export const COLUMNS: [string, string][] = [
  ["TODO", "A fazer"], ["READY", "Pronta"], ["IN_PROGRESS", "Em andamento"],
  ["BLOCKED", "Bloqueada"], ["DONE", "Concluída"], ["FAILED", "Falhou"],
];
export const columnLabel = (status: string) => COLUMNS.find(([key]) => key === status)?.[1] ?? status;

/** Colunas onde a pessoa pode soltar; em "Falhou" só o Bauer põe. */
export const canDrop = (from: string, to: string) => to !== from && to !== "FAILED" && COLUMNS.some(([key]) => key === to);
/** Um card na fila aparece onde foi solto, embora ainda espere a vez. */
export const shownColumn = (card: { status: string; queued: boolean }) => (card.queued ? "IN_PROGRESS" : card.status);

/** "há 5 s", "há 3 min": quanto tempo faz que o agente deu sinal. */
export function ago(value: string | undefined, now: number): string {
  const seconds = Math.max(0, Math.round((now - new Date(value ?? "").getTime()) / 1000));
  if (!Number.isFinite(seconds)) return "";
  if (seconds < 60) return `há ${seconds} s`;
  return seconds < 3600 ? `há ${Math.floor(seconds / 60)} min` : `há ${Math.floor(seconds / 3600)} h`;
}
/** Cards parados esperando a pessoa: bloqueados com motivo ou com aprovação aberta. */
export const waitingForYou = (board: Board | null) => Object.values(board?.columns ?? {}).flat()
  .filter((card) => (card.status === "BLOCKED" && card.has_error) || card.live.activity === WAITING_APPROVAL).length;
export const PHASE: Record<string, string> = { detail: "Detalhando: ", review: "Conferindo: " };
export const dollars = (value: number) => `US$ ${value.toFixed(2).replace(".", ",")}`;
/** Aceita vírgula ou ponto; texto que não é número vira NaN. */
export const parseDollars = (value: string) => (value.trim() ? Number(value.trim().replace(",", ".")) : NaN);
export const WAITING_APPROVAL = "Esperando a sua aprovação";
const RUN_STATUS: Record<string, string> = {
  running: "em execução", claimed: "em execução", succeeded: "concluída", failed: "falhou", blocked: "bloqueada",
  cancelled: "parada", stale: "abandonada", retrying: "vai tentar de novo",
};
export const runLabel = (status: string) => RUN_STATUS[status] ?? status;

export interface TrashCard { id: string; title: string; status: string; deleted_at: string }
export interface CardFields { title: string; description: string; priority: string; assignee: string }
export const EMPTY_CARD: CardFields = { title: "", description: "", priority: "medium", assignee: "" };
export const PRIORITIES = ["critical", "high", "medium", "low"];

/** Endereço do quadro com o projeto que está na tela, nunca o ativo no momento. */
export const kanbanUrl = (project: string, path = "", query: Record<string, string> = {}) => {
  const params = new URLSearchParams({ ...(project ? { project_id: project } : {}), ...query }).toString();
  return `/api/kanban${path}${params ? `?${params}` : ""}`;
};
export const cardFields = (card: CardFields): CardFields =>
  ({ title: card.title, description: card.description, priority: card.priority, assignee: card.assignee });
/** Só o que a pessoa mudou vai para o servidor. */
export function changedFields(before: CardFields, after: CardFields): Partial<CardFields> {
  return Object.fromEntries(Object.entries(after).filter(([key, value]) => before[key as keyof CardFields] !== value));
}
export const errorText = (err: unknown) => (err instanceof Error ? err.message : String(err)).replace(/^\d+: /, "");
export const isConflict = (err: unknown) => err instanceof Error && err.message.startsWith("409: ") && err.message.includes("mudou enquanto");

const PRIORITY: Record<string, string> = { critical: "crítica", urgent: "urgente", high: "alta", medium: "média", low: "baixa" };
export const priorityLabel = (value: string) => PRIORITY[value?.toLowerCase()] ?? value;

export const POLL_MS = 3000;
/** Após falha espera mais a cada vez, até 30 s, e nunca desiste. */
export const nextPoll = (failures: number) => Math.min(30_000, POLL_MS * 2 ** Math.min(failures, 5));

/** Todas as colunas sempre visíveis; nas concluídas, a mais nova em cima. */
export function visibleColumns(board: Board | null): { status: string; label: string; cards: Card[] }[] {
  const columns: Record<string, Card[]> = {};
  for (const card of Object.values(board?.columns ?? {}).flat()) (columns[shownColumn(card)] ??= []).push(card);
  const extra = Object.keys(columns).filter((key) => !COLUMNS.some(([known]) => known === key));
  return [...COLUMNS, ...extra.map((key): [string, string] => [key, key])].map(([status, label]) => {
    const cards = columns[status] ?? [];
    return { status, label, cards: status === "DONE" ? [...cards].reverse().sort((a, b) => b.moved_at.localeCompare(a.moved_at)) : cards };
  });
}

/** Linha do histórico em português; tipo desconhecido usa a mensagem gravada. */
export function eventText(event: CardDetail["events"][number]): string {
  if (event.to && event.to !== event.from) {
    return event.from ? `${columnLabel(event.from)} → ${columnLabel(event.to)}` : `Movida para ${columnLabel(event.to)}`;
  }
  if (event.type === "task.edited") {
    const fields: Record<string, string> = { title: "título", description: "descrição", priority: "prioridade", assignee: "responsável" };
    const names = event.message.split(", ").map((key) => fields[key] ?? key).join(", ");
    return event.actor === "bauer" ? `Bauer detalhou o card (${names})` : `Editado: ${names}`;
  }
  if (event.type === "task.deleted") return "Enviado para a lixeira";
  if (event.type === "task.restored") return "Recuperado da lixeira";
  if (event.type === "task.commented") return "Comentário adicionado";
  if (event.type === "task.metadata_updated") return "Dados do card atualizados";
  if (event.type === "task.created") return "Card criado";
  return event.message || event.type;
}
