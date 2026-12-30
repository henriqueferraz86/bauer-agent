import { describe, expect, it, vi } from "vitest";
import { api } from "./api/client";
import type { ChatActivityState, RunActivity } from "./chatActivity";
import { CONNECTION_LOST, formatIdle, liveStatus, mergeRecovered, parsePublicMessages, recoverMessages } from "./chatRecovery";
import { ChatMessage, ChatTurnState, runChatTurn } from "./chatStream";

const run = (patch: Partial<RunActivity> = {}): RunActivity => ({
  run_id: "r", task: "t", status: "running", agent_id: "bauer", agent_name: "Bauer", runtime: "agno",
  started_at: "2026-12-30T12:00:00Z", updated_at: "2026-12-30T12:00:00Z", idle_seconds: 12, stalled: false, interrupted: false,
  agents: [{ agent_id: "bauer", name: "Bauer", task: "t", status: "running", activity: "Executando ferramenta", tool_name: "run_command", updated_at: "2026-12-30T12:00:00Z" }],
  ...patch,
});
const state = (runs: RunActivity[], status: ChatActivityState["status"] = "ready"): ChatActivityState =>
  ({ sessionId: "s", snapshot: { session_id: "s", runs }, status });

describe("live status", () => {
  it("shows the last action and keeps counting between updates", () => {
    expect(liveStatus(state([run()]), true, 3)).toEqual({ tone: "ok", text: "Trabalhando: usando run_command · última ação há 15 s" });
  });
  it("tells stalled, waiting and offline apart, and stays quiet when idle", () => {
    expect(liveStatus(state([run({ stalled: true, idle_seconds: 300 })]), false, 0)?.text).toContain("Sem sinal há 5 min");
    expect(liveStatus(state([run({ status: "waiting_approval", stalled: false })]), true, 0)?.tone).toBe("wait");
    expect(liveStatus(state([], "unavailable"), true, 0)?.tone).toBe("bad");
    expect(liveStatus(state([run({ status: "completed" })]), false, 0)).toBeNull();
  });
  it("formats long waits", () => expect([formatIdle(59), formatIdle(60), formatIdle(3720)]).toEqual(["59 s", "1 min", "1 h 2 min"]));
});

describe("recovering a cut request", () => {
  const local: ChatMessage[] = [
    { role: "user", text: "antes" }, { role: "assistant", text: "ok" },
    { role: "user", text: "feche a T1" }, { role: "assistant", text: CONNECTION_LOST, interrupted: true, toolActivityCount: 2 },
  ];
  const saved = parsePublicMessages({ messages: [
    { role: "user", content: "feche a T1" }, { role: "assistant", content: "resposta antiga" },
    { role: "user", content: "feche a T1" }, { role: "assistant", content: "Fui reiniciado" },
    { role: "tool", content: "x" }, { role: "user", content: "[Retomada]" }, { role: "assistant", content: "Pronto" },
  ] });

  it("replaces only the cut part, from the latest matching request", () => {
    const merged = mergeRecovered(local, saved, false)!;
    expect(merged.map((m) => m.text)).toEqual(["antes", "ok", "feche a T1", "Fui reiniciado", "[Retomada]", "Pronto"]);
    expect(merged.some((m) => m.interrupted)).toBe(false);
    expect(merged[3].toolActivityCount).toBe(2);
  });
  it("keeps watching while the resumed request works", () => {
    const partial = mergeRecovered(local, saved.slice(0, 4), true)!;
    expect(partial[3]).toMatchObject({ text: "Fui reiniciado", interrupted: true });
    expect(mergeRecovered(partial, saved, false)!.map((m) => m.text)).toContain("Pronto");
  });
  it("waits when the server has nothing yet", () => {
    expect(mergeRecovered(local, parsePublicMessages({ messages: [{ role: "user", content: "outra" }, { role: "assistant", content: "x" }] }), false)).toBeNull();
    expect(parsePublicMessages("lixo")).toEqual([]);
  });
  it("asks the server only when something was cut", async () => {
    const get = vi.spyOn(api, "get").mockResolvedValue({ messages: [] });
    expect(await recoverMessages(local.slice(0, 2), "s", state([]))).toBeNull();
    expect(get).not.toHaveBeenCalled();
    await recoverMessages(local, "s", state([]));
    expect(get).toHaveBeenCalledWith("/sessions/s/messages");
    get.mockRestore();
  });
});

describe("a stream that ends without done", () => {
  it.each(["silent", "error"])("marks the message as cut (%s)", async (kind) => {
    let saved: ChatTurnState | undefined;
    await runChatTurn({ messages: [], sessionId: "s" }, "x", (next) => { saved = next; }, async (_path, emit) => {
      emit({ event: "message", data: "começo" });
      if (kind === "error") throw new Error("network");
    });
    expect(saved?.messages[1]).toMatchObject({ interrupted: true, streaming: false, text: `começo\n\n${CONNECTION_LOST}` });
    expect(saved?.busy).toBe(false);
  });
});
