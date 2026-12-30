import { describe, expect, it } from "vitest";
import { changedFields, columnLabel, EMPTY_CARD, eventText, isConflict, kanbanUrl, nextPoll, visibleColumns, type Board, type Card } from "./kanban";

const card = (id: string, status: string): Card => ({ id, title: id, status, priority: "medium", assignee: "", comments: 0, has_error: false, moved_at: "" });
const event = { at: "", type: "x", actor: "", from: "", to: "", message: "" };

describe("quadro", () => {
  it("mostra todas as colunas na ordem e a concluída mais nova primeiro", () => {
    const board: Board = { columns: { DONE: [card("1", "DONE"), card("2", "DONE")], REVISAO: [card("3", "REVISAO")] }, total: 3, revision: "r", project: null };
    const columns = visibleColumns(board);
    expect(columns.map((c) => c.status)).toEqual(["TODO", "READY", "IN_PROGRESS", "BLOCKED", "DONE", "FAILED", "REVISAO"]);
    expect(columns[4].cards.map((c) => c.id)).toEqual(["2", "1"]);
    expect(board.columns.DONE[0].id).toBe("1");
    board.columns.DONE[0].moved_at = "2026-12-30T12:00:00Z";
    expect(visibleColumns(board)[4].cards.map((c) => c.id)).toEqual(["1", "2"]);
    expect(visibleColumns(null)).toHaveLength(6);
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
