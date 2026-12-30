/** Recupera do servidor um pedido cuja conexão caiu no meio (reinício do Bauer, rede). */
import { api } from "./api/client";
import { redactLocalText } from "./localSession";
import type { ChatActivityState, RunActivity } from "./chatActivity";
import type { ChatMessage } from "./chatStream";

export const CONNECTION_LOST =
  "A conexão com o Bauer caiu no meio da resposta. Se ele foi reiniciado, retoma sozinho em instantes; a conversa se atualiza aqui.";

export const isActive = (run: RunActivity) => !["completed", "failed", "cancelled"].includes(run.status);

interface PublicMessage { role: "user" | "assistant"; text: string }

export function parsePublicMessages(value: unknown): PublicMessage[] {
  const items = (value as { messages?: unknown } | null)?.messages;
  if (!Array.isArray(items)) return [];
  return items.flatMap((item) => {
    const message = item as { role?: unknown; content?: unknown } | null;
    return message && (message.role === "user" || message.role === "assistant")
      && typeof message.content === "string" && message.content.trim()
      ? [{ role: message.role, text: message.content }] : [];
  });
}

/** Troca o trecho interrompido pelo que o servidor gravou. `null` = ainda não há nada gravado. */
export function mergeRecovered(local: ChatMessage[], saved: PublicMessage[], working: boolean): ChatMessage[] | null {
  const cut = local.findIndex((message) => message.interrupted);
  const asked = local[cut - 1];
  if (cut < 1 || asked?.role !== "user") return null;
  let start = saved.length - 1;
  while (start >= 0 && !(saved[start].role === "user" && redactLocalText(saved[start].text).trim() === redactLocalText(asked.text).trim())) start -= 1;
  const tail = saved.slice(start);
  if (start < 0 || tail.length < 2) return null;
  const waiting = working || tail[tail.length - 1].role === "user";
  return [
    ...local.slice(0, cut - 1), asked,
    ...tail.slice(1).map((message, index, all) => ({
      ...message,
      ...(index === 0 ? { toolActivities: local[cut].toolActivities, toolActivityCount: local[cut].toolActivityCount } : {}),
      ...(waiting && index === 0 && all.length > 0 ? { interrupted: true } : {}),
    })),
  ];
}

export async function recoverMessages(local: ChatMessage[], sessionId: string, activity: ChatActivityState): Promise<ChatMessage[] | null> {
  if (!sessionId || activity.status !== "ready" || !local.some((message) => message.interrupted)) return null;
  const saved = parsePublicMessages(await api.get<unknown>(`/sessions/${encodeURIComponent(sessionId)}/messages`));
  return mergeRecovered(local, saved, Boolean(activity.snapshot?.runs.some(isActive)));
}

export function formatIdle(seconds: number): string {
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

/** Uma linha que responde "ele está trabalhando ou travou?". `null` = nada a dizer. */
export function liveStatus(state: ChatActivityState, busy: boolean, waited: number): { tone: "ok" | "wait" | "bad"; text: string } | null {
  const run = state.snapshot?.runs.find(isActive);
  if (state.status === "unavailable" && (busy || run)) {
    return { tone: "bad", text: "Sem conexão com o Bauer. Tentando de novo…" };
  }
  if (!run) return null;
  const idle = formatIdle(run.idle_seconds + waited);
  if (run.status === "waiting_approval") return { tone: "wait", text: "Parado, esperando a sua aprovação." };
  if (run.status === "paused") return { tone: "wait", text: "Pausado." };
  if (run.stalled) return { tone: "bad", text: `Sem sinal há ${idle}. O pedido provavelmente parou; você pode enviar outro.` };
  const agent = run.agents.find((item) => item.tool_name) ?? run.agents[0];
  const doing = agent?.tool_name ? `usando ${agent.tool_name}` : (agent?.activity || "pensando").toLowerCase();
  return { tone: "ok", text: `Trabalhando: ${doing} · última ação há ${idle}` };
}
