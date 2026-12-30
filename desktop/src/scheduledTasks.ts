export type ScheduledRun = {
  id: string; run_id: string; status: string; due_at: string; started_at: string;
  finished_at: string; error: string; answer: string; manual: boolean;
};
export type ScheduledTask = {
  id: string; name: string; prompt: string; schedule: string; timezone: string;
  status: string; paused_reason: string; next_run_at: string; last_run_at: string;
  run_count: number; fail_count: number;
  project: { id: string; name: string } | null; runs: ScheduledRun[];
};
export type ScheduledTasksData = { active: boolean; blocked: boolean; timezone: string; tasks: ScheduledTask[] };
export type RunFilter = "all" | "completed" | "failed";

const RUN_LABELS: Record<string, [string, string]> = {
  running: ["rodando", ""], waiting_approval: ["esperando aprovação", " accent"],
  completed: ["sucesso", " green"], failed: ["falhou", " red"], skipped: ["não rodou", ""],
};
const DAYS: Record<string, string> = {
  mon: "seg", tue: "ter", wed: "qua", thu: "qui", fri: "sex", sat: "sáb", sun: "dom", sab: "sáb",
};

export const runLabel = (status: string): [string, string] => RUN_LABELS[status] || [status, ""];

/** Texto da agenda como se fala; o que não é reconhecido aparece como foi escrito. */
export function scheduleLabel(task: Pick<ScheduledTask, "schedule">): string {
  const raw = task.schedule.trim().toLowerCase();
  const daily = raw.match(/^daily\s+(\d{1,2}:\d{2})$/);
  if (daily) return `todo dia às ${daily[1]}`;
  const weekly = raw.match(/^weekly\s+(\S+)\s+(\d{1,2}:\d{2})$/);
  if (weekly) return `${weekly[1].split(",").map((day) => DAYS[day] || day).join(", ")} às ${weekly[2]}`;
  const every = raw.match(/^every\s+(\d+)\s*([mhd])$/);
  if (every) return `a cada ${every[1]} ${{ m: "min", h: "h", d: "dia(s)" }[every[2]]}`;
  const once = raw.match(/^at\s+(\d{4})-(\d{2})-(\d{2})[t ](\d{2}:\d{2})/);
  if (once) return `uma vez, em ${once[3]}/${once[2]}/${once[1]} às ${once[4]}`;
  return task.schedule;
}

/** Monta o texto que o servidor entende a partir do formulário. */
export function buildSchedule(kind: string, time: string, days: string[], date: string, hours: string): string {
  if (kind === "weekly") return days.length && time ? `weekly ${days.join(",")} ${time}` : "";
  if (kind === "every") return Number(hours) > 0 ? `every ${Number(hours)}h` : "";
  if (kind === "once") return date && time ? `at ${date}T${time}` : "";
  return time ? `daily ${time}` : "";
}

export function filterRuns(runs: ScheduledRun[], filter: RunFilter): ScheduledRun[] {
  return filter === "all" ? runs : runs.filter((run) => run.status === filter);
}
