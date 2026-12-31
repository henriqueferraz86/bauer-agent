import { describe, expect, it } from "vitest";
import { ago, canDrop, changedFields, dollars, parseDollars, columnLabel, EMPTY_CARD, eventText, isConflict, kanbanUrl, nextPoll, visibleColumns, waitingForYou, type Board, type Card } from "./kanban";

const card = (id: string, status: string): Card => ({ id, title: id, status, priority: "medium", assignee: "", comments: 0, has_error: false, moved_at: "", queued: false, live: {} });
const event = { at: "", type: "x", actor: "", from: "", to: "", message: "" };

describe("quadro", () => {
  it("mostra todas as colunas na ordem e a concluída mais nova primeiro", () => {
    const board: Board = { columns: { DONE: [card("1", "DONE"), card("2", "DONE")], REVISAO: [card("3", "REVISAO")] }, total: 3, revision: "r", can_run: true, auto: null, project: null };
    const columns = visibleColumns(board);
    expect(columns.map((c) => c.status)).toEqual(["TODO", "READY", "IN_PROGRESS", "BLOCKED", "DONE", "FAILED", "REVISAO"]);
    expect(columns[4].cards.map((c) => c.id)).toEqual(["2", "1"]);
    expect(board.columns.DONE[0].id).toBe("1");
    board.columns.DONE[0].moved_at = "2026-12-30T12:00:00Z";
    expect(visibleColumns(board)[4].cards.map((c) => c.id)).toEqual(["1", "2"]);
    expect(visibleColumns(null)).toHaveLength(6);
  });
  it("mostra o card da fila onde foi solto e conta quem espera a pessoa", () => {
    const queued = { ...card("1", "READY"), queued: true };
    const blocked = { ...card("2", "BLOCKED"), has_error: true };
    const asking = { ...card("3", "IN_PROGRESS"), live: { phase: "running" as const, activity: "Esperando a sua aprovação" } };
    const board: Board = { columns: { READY: [queued], BLOCKED: [blocked, card("4", "BLOCKED")], IN_PROGRESS: [asking] }, total: 4, revision: "r", can_run: true, auto: null, project: null };
    expect(visibleColumns(board).map((c) => c.cards.length)).toEqual([0, 0, 2, 2, 0, 0]);
    expect(waitingForYou(board)).toBe(2);
    expect([canDrop("TODO", "IN_PROGRESS"), canDrop("TODO", "TODO"), canDrop("TODO", "FAILED"), canDrop("TODO", "OUTRA")]).toEqual([true, false, false, false]);
  });
  it("lê e mostra o limite de gasto com vírgula", () => {
    expect([parseDollars("1,50"), parseDollars("2.5"), parseDollars(""), parseDollars("abc")]).toEqual([1.5, 2.5, NaN, NaN]);
    expect(dollars(1.5)).toBe("US$ 1,50");
  });
  it("diz há quanto tempo o agente deu sinal", () => {
    const now = Date.parse("2026-12-30T12:00:00Z");
    expect(["2026-12-30T11:59:55Z", "2026-12-30T11:57:00Z", "2026-12-30T09:30:00Z", undefined].map((at) => ago(at, now))).toEqual(["há 5 s", "há 3 min", "há 2 h", ""]);
  });
  it("recua em falha sem nunca parar de tentar", () => {
    expect([0, 1, 2, 3, 4, 50].map(nextPoll)).toEqual([3000, 6000, 12000, 24000, 30000, 30000]);
  });
  it("manda só o que mudou, para o projeto que está na tela", () => {
    expect(changedFields(EMPTY_CARD, { ...EMPTY_CARD, title: "a" })).toEqual({ title: "a" });
    expect(kanbanUrl("p 1", "/002", { revision: "x" })).toBe("/api/kanban/002?project_id=p+1&revision=x");
    expect(kanbanUrl("")).toBe("/api/kanban");
    expect(isConflict(new Error("409: Este card mudou enquanto você o editava."))).toBe(true);
    expect(isConflict(new Error("409: Este card está em execução."))).toBe(false);
  });
  it("conta o histórico em português", () => {
    expect(eventText({ ...event, from: "TODO", to: "DONE" })).toBe("A fazer → Concluída");
    expect(eventText({ ...event, to: "READY" })).toBe("Movida para Pronta");
    expect(eventText({ ...event, type: "task.commented", message: "x" })).toBe("Comentário adicionado");
    expect(eventText({ ...event, message: "Worker iniciado" })).toBe("Worker iniciado");
    expect(eventText({ ...event, type: "task.edited", message: "title, priority" })).toBe("Editado: título, prioridade");
    expect(columnLabel("OUTRA")).toBe("OUTRA");
  });
});
