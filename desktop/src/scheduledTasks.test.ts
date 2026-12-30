import { describe, expect, it } from "vitest";
import { buildSchedule, filterRuns, runLabel, scheduleLabel, type ScheduledRun } from "./scheduledTasks";

describe("tarefas agendadas", () => {
  it("fala a agenda em português e mantém o que não reconhece", () => {
    expect(scheduleLabel({ schedule: "daily 09:00" })).toBe("todo dia às 09:00");
    expect(scheduleLabel({ schedule: "weekly mon,fri 18:30" })).toBe("seg, sex às 18:30");
    expect(scheduleLabel({ schedule: "every 2h" })).toBe("a cada 2 h");
    expect(scheduleLabel({ schedule: "at 2027-01-31T10:00" })).toBe("uma vez, em 31/01/2027 às 10:00");
    expect(scheduleLabel({ schedule: "cron: 0 9 * * *" })).toBe("cron: 0 9 * * *");
  });
  it("só monta agenda completa", () => {
    expect(buildSchedule("daily", "09:00", [], "", "")).toBe("daily 09:00");
    expect(buildSchedule("weekly", "09:00", [], "", "")).toBe("");
    expect(buildSchedule("weekly", "09:00", ["mon", "wed"], "", "")).toBe("weekly mon,wed 09:00");
    expect(buildSchedule("once", "10:00", [], "2027-01-31", "")).toBe("at 2027-01-31T10:00");
    expect(buildSchedule("every", "", [], "", "0")).toBe("");
  });
  it("separa sucesso de falha", () => {
    const runs = ["completed", "failed", "skipped"].map((status) => ({ status } as ScheduledRun));
    expect(filterRuns(runs, "failed")).toHaveLength(1);
    expect(filterRuns(runs, "all")).toHaveLength(3);
    expect(runLabel("waiting_approval")[0]).toBe("esperando aprovação");
  });
});
