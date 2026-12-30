/** Regras do quadro que não dependem da tela. */

export interface Card {
  id: string; title: string; status: string; priority: string; assignee: string; comments: number; has_error: boolean;
  moved_at: string;
}
export interface Board {
  columns: Record<string, Card[]>; total: number; revision: string; project: { id: string; name: string } | null;
}
export interface CardDetail {
  id: string; title: string; status: string; description: string; priority: string; assignee: string;
  parent_id: string; spec_id: string; created_at: string; last_error: string;
  revision: string; masked: string[]; running: boolean; can_detail: boolean;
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
  const columns = board?.columns ?? {};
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
