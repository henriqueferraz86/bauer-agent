// Autopilot por projeto: tipos e textos do cartão e da revisão.

export interface AutopilotFile { path: string; kind: "added" | "modified" | "deleted"; pending: boolean }
export interface AutopilotRun {
  id: string; goal: string; status: string; reason: string; partial: boolean;
  review: "running" | "pending" | "empty" | "applied" | "discarded";
  models: string[]; limits: { minutes?: number; max_cost_usd?: number; max_requests?: number };
  usage: { requests?: number; tokens?: number; cost_usd?: number; unknown?: number; closed_by?: string };
  stage: string; activity: string; stopping: boolean; started_at?: number; finished_at?: number;
  tasks: { title: string; status: string; error?: string }[];
  check?: { ok?: boolean; command?: string; output?: string } | null;
  files: AutopilotFile[]; applied: string[]; conflicts: string[];
}
export interface AutopilotView {
  runs: AutopilotRun[]; blocked: boolean; busy_elsewhere: string; secrets: string[];
  last: { models: string[]; limits: AutopilotRun["limits"]; check: string };
}
export interface ModelOptions { chatgpt: { ready: boolean; models: string[] }; openrouter: { ready: boolean; models: string[] } }
export interface FileDiff { path: string; kind: string; lines: string[]; note: string; sizes: number[] }

export interface Form { goal: string; main: string; reserve: string; minutes: string; usd: string; requests: string; check: string }

/** Sugestão inicial: a assinatura como principal e a OpenRouter como reserva. */
export function startForm(options: ModelOptions | null, last?: AutopilotView["last"]): Form {
  const used = last?.models ?? [];
  const chatgpt = options?.chatgpt.ready ? options.chatgpt.models[0] : "";
  const openrouter = options?.openrouter.ready ? options.openrouter.models[0] : "";
  const main = used[0] || (chatgpt ? `chatgpt:${chatgpt}` : openrouter ? `openrouter:${openrouter}` : "");
  const spare = openrouter ? `openrouter:${openrouter}` : "";
  const limits = last?.limits ?? {};
  return {
    goal: "", main, reserve: used.length ? used[1] ?? "" : spare !== main ? spare : "",
    minutes: String(limits.minutes ?? 15), usd: (limits.max_cost_usd ?? 0.5).toFixed(2).replace(".", ","),
    requests: String(limits.max_requests ?? 60), check: last?.check ?? "",
  };
}

const MODEL = /^(chatgpt|openrouter):[\w./:@-]+$/;

/** O que falta para poder ligar; vazio quando está tudo certo. */
export function formProblem(form: Form, usd: number): string {
  if (!form.goal.trim()) return "Escreva a meta.";
  if (!MODEL.test(form.main)) return "Escolha o modelo principal.";
  if (form.reserve && !MODEL.test(form.reserve)) return "Informe o nome do modelo reserva.";
  const minutes = Number(form.minutes), requests = Number(form.requests);
  if (!Number.isInteger(minutes) || minutes < 1 || minutes > 120) return "O tempo vai de 1 a 120 minutos.";
  if (!(usd > 0 && usd <= 20)) return "O gasto vai de US$ 0,01 a US$ 20,00.";
  if (!Number.isInteger(requests) || requests < 1 || requests > 500) return "Os pedidos vão de 1 a 500.";
  return "";
}

export const modelName = (value: string) => {
  const [account, ...rest] = value.split(":");
  const name = rest.join(":");
  return account === "chatgpt" ? `${name} (assinatura ChatGPT)` : account === "openrouter" ? `${name} (OpenRouter)` : value;
};

const STAGE: Record<string, string> = {
  copying: "Copiando o projeto", working: "Trabalhando", saving: "Guardando o resultado",
};
export const stageLabel = (run: AutopilotRun) => (run.stopping ? "Parando" : STAGE[run.stage] ?? "Preparando");

const STATUS: Record<string, [string, string]> = {
  running: ["Trabalhando", "accent"], completed: ["Terminou", "green"], failed: ["Não terminou", "red"],
  stopped: ["Parado", ""], interrupted: ["Interrompido", ""],
};
export const statusLabel = (status: string) => STATUS[status] ?? [status, ""];

const TASK: Record<string, string> = {
  TODO: "A fazer", READY: "Na fila", IN_PROGRESS: "Fazendo", REVIEW: "Conferindo", DONE: "Feita", BLOCKED: "Travada", FAILED: "Falhou",
};
export const taskLabel = (status: string) => TASK[status] ?? status;

/** O plano de um passo só vem com "Execute:" na frente. */
export const taskTitle = (title: string) => title.replace(/^Execute: /, "");

export const KIND: Record<string, string> = { added: "novo", modified: "alterado", deleted: "apagado" };

export function reviewLabel(run: AutopilotRun): string {
  const waiting = run.files.filter((file) => file.pending).length;
  switch (run.review) {
    case "pending": return waiting === 1 ? "1 arquivo espera a sua revisão" : `${waiting} arquivos esperam a sua revisão`;
    case "applied": return `${run.applied.length} de ${run.files.length} arquivos aplicados`;
    case "discarded": return "Descartado";
    case "empty": return "Nenhum arquivo mudou";
    default: return "";
  }
}

export function duration(run: AutopilotRun, now: number): string {
  if (!run.started_at) return "—";
  const seconds = Math.max(0, Math.round((run.finished_at ?? now / 1000) - run.started_at));
  return seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${String(seconds % 60).padStart(2, "0")} s`;
}

/** Linha do diff: a cor vem do primeiro caractere. */
export const lineClass = (line: string) =>
  (line.startsWith("@@") ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "");
