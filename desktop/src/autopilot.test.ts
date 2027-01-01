import { describe, expect, it } from "vitest";
import { duration, formProblem, lineClass, modelName, reviewLabel, stageLabel, startForm, type AutopilotRun, type ModelOptions } from "./autopilot";

const run = (extra: Partial<AutopilotRun> = {}): AutopilotRun => ({
  id: "1", goal: "x", status: "running", reason: "", partial: false, review: "running", models: [], limits: {}, usage: {},
  stage: "", activity: "", stopping: false, tasks: [], files: [], applied: [], conflicts: [], ...extra,
});
const options: ModelOptions = { chatgpt: { ready: true, models: ["gpt-a"] }, openrouter: { ready: true, models: ["empresa/b"] } };

describe("autopilot", () => {
  it("sugere a assinatura como principal e a OpenRouter como reserva", () => {
    expect(startForm(options)).toMatchObject({ main: "chatgpt:gpt-a", reserve: "openrouter:empresa/b", minutes: "15", usd: "0,50" });
    const alone = startForm({ ...options, chatgpt: { ready: false, models: [] } });
    expect([alone.main, alone.reserve]).toEqual(["openrouter:empresa/b", ""]);
    expect(startForm(null).main).toBe("");
  });
  it("repete as escolhas da última vez, inclusive ficar sem reserva", () => {
    const last = { models: ["openrouter:c/d"], limits: { minutes: 30, max_cost_usd: 1, max_requests: 9 }, check: "pytest" };
    expect(startForm(options, last)).toEqual({ goal: "", main: "openrouter:c/d", reserve: "", minutes: "30", usd: "1,00", requests: "9", check: "pytest" });
  });
  it("diz o que falta antes de ligar", () => {
    const form = { ...startForm(options), goal: "testar" };
    expect(formProblem(form, 0.5)).toBe("");
    expect(formProblem({ ...form, goal: " " }, 0.5)).toContain("meta");
    expect(formProblem({ ...form, main: "openrouter:" }, 0.5)).toContain("principal");
    expect(formProblem({ ...form, reserve: "openrouter:" }, 0.5)).toContain("reserva");
    expect(formProblem({ ...form, minutes: "121" }, 0.5)).toContain("120");
    expect(formProblem(form, NaN)).toContain("gasto");
    expect(formProblem({ ...form, requests: "501" }, 0.5)).toContain("500");
  });
  it("mostra etapa, tempo e o que espera revisão", () => {
    expect([stageLabel(run({ stage: "copying" })), stageLabel(run({ stage: "working", stopping: true })), stageLabel(run())]).toEqual(["Copiando o projeto", "Parando", "Preparando"]);
    expect(duration(run({ started_at: 100 }), 175_000)).toBe("1 min 15 s");
    expect(duration(run({ started_at: 100, finished_at: 130 }), 999_000)).toBe("30 s");
    const files = [{ path: "a", kind: "added" as const, pending: true }, { path: "b", kind: "deleted" as const, pending: false }];
    expect(reviewLabel(run({ review: "pending", files }))).toBe("1 arquivo espera a sua revisão");
    expect(reviewLabel(run({ review: "applied", files, applied: ["b"] }))).toBe("1 de 2 arquivos aplicados");
    expect(modelName("openrouter:a/b:free")).toBe("a/b:free (OpenRouter)");
    expect(["+a", "-a", "@@ x", " a"].map(lineClass)).toEqual(["add", "del", "hunk", ""]);
  });
});
