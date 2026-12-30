import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api/client";
import { nextPoll, type Board } from "./kanban";

export interface BoardState { board: Board | null; updatedAt: number; error: string; refresh: () => void }

/** Quadro sempre atual: consulta com a tela visível, recua em falha e volta na hora ao retornar à aba. */
export function useBoard(project: string): BoardState {
  const [board, setBoard] = useState<Board | null>(null);
  const [updatedAt, setUpdatedAt] = useState(0);
  const [error, setError] = useState("");
  const refreshRef = useRef<() => void>(() => {});

  useEffect(() => {
    let disposed = false;
    let timer = 0;
    let failures = 0;
    let running = false;
    setBoard(null); setUpdatedAt(0); setError("");

    async function load() {
      window.clearTimeout(timer);
      if (running) return;
      running = true;
      try {
        const next = await api.get<Board>(`/api/kanban${project ? `?project_id=${encodeURIComponent(project)}` : ""}`);
        if (disposed) return;
        failures = 0;
        setBoard((current) => (current?.revision === next.revision && current.project?.id === next.project?.id ? current : next));
        setUpdatedAt(Date.now()); setError("");
      } catch (err) {
        if (disposed) return;
        failures += 1;
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        running = false;
        if (!disposed && !document.hidden) timer = window.setTimeout(load, nextPoll(failures));
      }
    }
    const wake = () => { if (document.hidden) window.clearTimeout(timer); else void load(); };
    refreshRef.current = () => void load();
    void load();
    document.addEventListener("visibilitychange", wake);
    window.addEventListener("online", wake);
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", wake);
      window.removeEventListener("online", wake);
    };
  }, [project]);

  return { board, updatedAt, error, refresh: useCallback(() => refreshRef.current(), []) };
}
