import { ApprovalsById, ApprovalCard, mergeApproval, parseApprovalEvent, updateApprovalRequest } from "./approvalState";
/** A chat turn belongs to the application and survives screen navigation. */
import { streamSSE, SSEEvent } from "./api/client";
import { parseToolActivityEvent, ToolActivity } from "./toolActivity";
import { ChatProjectContext, parseChatProjectContext } from "./chatProjectContext";
import { ChatActivitySnapshot, chatActivityStore, parseChatActivity } from "./chatActivity";
import { onLocalSessionCleared } from "./localSession";
import { CONNECTION_LOST } from "./chatRecovery";

export interface ChatMessage {
  role: "user" | "assistant";
  text: string;
  loop?: {
    runId: string;
    state: string;
    rounds: number;
    toolCalls: number;
    costUsd: number;
    activity?: string;
    stopReason?: string | null;
  };
  approvals?: ApprovalsById;
  approvalTurnEnded?: boolean;
  streaming?: boolean;
  /** A conexão caiu antes do fim; o texto definitivo vem do servidor. */
  interrupted?: boolean;
  toolActivities?: ToolActivity[];
  toolActivityCount?: number;
}

export interface ChatTurnState {
  messages: ChatMessage[];
  sessionId: string;
  busy: boolean;
  tokensPerSecond?: number;
  /** Modelo que atende este turno, quando difere do configurado. */
  turnModel?: string;
  projectContext?: ChatProjectContext;
  activity?: ChatActivitySnapshot;
}

export function parseRouteModel(data: string): string {
  try {
    const route = JSON.parse(data) as { provider?: unknown; model?: unknown };
    if (typeof route.model !== "string" || !route.model) return "";
    return typeof route.provider === "string" && route.provider ? `${route.provider} / ${route.model}` : route.model;
  } catch {
    return "";
  }
}

let active: ChatTurnState | null = null;
/** Muda a cada logout: um turno iniciado antes não escreve mais nada depois. */
let generation = 0;
const listeners = new Set<(state: ChatTurnState) => void>();

/**
 * WEB-08: logout/expiração esquece o turno em memória. O SSE pode continuar
 * chegando (o servidor termina o turno), mas o turno antigo perde o direito de
 * publicar e persistir: senão ele regravaria no localStorage a conversa que o
 * logout acabou de apagar.
 */
export function resetChatTurn(): void {
  generation += 1;
  active = null;
}

onLocalSessionCleared(() => {
  resetChatTurn();
  chatActivityStore.selectSession("", true);
});
chatActivityStore.subscribe((state) => {
  if (active && state.sessionId === active.sessionId) active = { ...active, activity: state.snapshot ?? undefined };
});

export function currentChatTurn(): ChatTurnState | null {
  return active;
}

export function subscribeChatTurn(listener: (state: ChatTurnState) => void): () => void {
  listeners.add(listener);
  if (active) listener(active);
  return () => { listeners.delete(listener); };
}

export function updateChatApproval(id: string, patch: Partial<ApprovalCard>): void {
  if (!active) return;
  active = { ...active, messages: active.messages.map((m) => ({ ...m, approvals: updateApprovalRequest(m.approvals, id, patch) })) };
  listeners.forEach((listener) => { try { listener(active!); } catch { /* detached subscriber */ } });
}

export async function runChatTurn(
  state: { messages: ChatMessage[]; sessionId: string },
  text: string,
  persist: (state: ChatTurnState) => void,
  stream: typeof streamSSE = streamSSE,
): Promise<string> {
  if (active?.busy) throw new Error("A chat turn is already running");
  const turnGeneration = generation;
  const stale = () => turnGeneration !== generation;
  chatActivityStore.selectSession(state.sessionId);
  active = {
    ...state, busy: true,
    activity: chatActivityStore.current().snapshot ?? undefined,
    messages: [...state.messages, { role: "user", text }, { role: "assistant", text: "", streaming: true }],
  };
  let responseText = "";
  let finished = false;
  let chars = 0;
  let started = 0;
  const publish = () => {
    if (!active || stale()) return;
    // Storage and mounted views are auxiliary; neither can strand a turn.
    try { persist(active); } catch { /* storage unavailable/full */ }
    listeners.forEach((listener) => {
      try { listener(active!); } catch { /* detached/broken subscriber */ }
    });
  };
  const updateLast = (update: (message: ChatMessage) => void) => {
    if (!active || stale()) return;
    const messages = [...active.messages];
    const last = { ...messages[messages.length - 1] };
    update(last);
    messages[messages.length - 1] = last;
    active = { ...active, messages };
  };
  publish();
  const query = new URLSearchParams({ message: text });
  if (state.sessionId) query.set("session_id", state.sessionId);
  try {
    await stream(`/stream?${query}`, (event: SSEEvent) => {
      if (!active || stale()) return;
      if (event.event === "context") {
        const context = parseChatProjectContext(event.data);
        if (!context) return;
        active = { ...active, projectContext: context, sessionId: context.session_id ?? active.sessionId };
        chatActivityStore.selectSession(active.sessionId);
      } else if (event.event === "activity" || event.event === "internal") {
        let payload: unknown = event.data;
        if (event.event === "internal") {
          try {
            const metadata = JSON.parse(event.data);
            if (metadata?.kind !== "chat.activity") return;
            payload = metadata.payload;
          } catch { return; }
        }
        const snapshot = parseChatActivity(payload);
        if (!snapshot) { chatActivityStore.unavailable(); return; }
        if (!active.sessionId && snapshot.session_id) {
          active = { ...active, sessionId: snapshot.session_id };
          chatActivityStore.selectSession(active.sessionId);
        }
        if (!chatActivityStore.accept(snapshot)) return;
        active = { ...active, activity: snapshot };
      } else if (event.event === "approval") {
        const approval = parseApprovalEvent(event.data);
        if (!approval) return;
        if (approval.session_id) active = { ...active, sessionId: approval.session_id };
        updateLast((last) => { last.approvals = mergeApproval(last.approvals, approval); });
      } else if (event.event === "tool") {
        const activity = parseToolActivityEvent(event.data);
        if (!activity) return;
        updateLast((last) => {
          last.toolActivities = [...(last.toolActivities ?? []), activity].slice(-20);
          last.toolActivityCount = (last.toolActivityCount ?? 0) + 1;
        });
      } else if (event.event === "route") {
        const turnModel = parseRouteModel(event.data);
        if (!turnModel) return;
        active = { ...active, turnModel };
      } else if (["skill", "tool_result", "debug", "internal"].includes(event.event)) {
        return;
      } else if (event.event === "done") {
        finished = true;
        active = { ...active, sessionId: event.data };
        updateLast((last) => { last.streaming = false; last.approvalTurnEnded = true; });
      } else if (event.event === "message") {
        updateLast((last) => { last.text += event.data; });
        responseText += event.data;
        const now = performance.now();
        if (!started) started = now;
        chars += event.data.length;
        const seconds = (now - started) / 1000;
        if (seconds > 0.4) active = { ...active!, tokensPerSecond: chars / 4 / seconds };
      } else return;
      // Persistence is independent of React state and mounted subscribers.
      publish();
    });
    // Conexão encerrada sem o "done" também é corte, mesmo sem erro de rede.
    if (!finished) throw new Error("stream ended early");
  } catch {
    chatActivityStore.unavailable();
    updateLast((last) => {
      last.interrupted = true;
      last.text += `${last.text ? "\n\n" : ""}${CONNECTION_LOST}`;
    });
  } finally {
    if (!stale()) {
      updateLast((last) => { last.streaming = false; last.approvalTurnEnded = true; });
      active = { ...active!, busy: false };
      publish();
      active = null;
    }
  }
  return responseText;
}
