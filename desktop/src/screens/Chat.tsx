import {
  ApprovalCard, ApprovalScope, approvalStatusText, canApproveRun,
  restoreApprovals, mergeLoopApprovals, loopIsActive, submitApprovalDecision, updateApprovalRequest,
} from "../approvalState";
import { updateChatApproval } from "../chatStream";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, isNoSpeechError } from "../api/client";
import Hud, { HudData } from "../components/Hud";
import Markdown from "../components/Markdown";
import { sanitizeToolActivity, ToolActivity } from "../toolActivity";
import { ChatMessage as Message, ChatTurnState, currentChatTurn, runChatTurn, subscribeChatTurn } from "../chatStream";
import { MODEL_SELECTION_EVENT, ModelSelection, refreshModelSelection, selectAutomatic, switchModel } from "../modelSelection";
import { ChatContextLoader, ChatProjectContext, chatContextDescription, parseChatProjectContext } from "../chatProjectContext";
import ChatLiveStatus from "../components/ChatLiveStatus";
import { recoverMessages } from "../chatRecovery";
import { redactLocalText } from "../localSession";
import { activityPollDelay, chatActivityStore, stripLeakedActivityPrefix } from "../chatActivity";
import ChatActivityPanel from "../components/ChatActivityPanel";
import {
  extractWakeCommand,
  isVoiceStop,
  requestMicrophone,
  speakBrowserFallback,
  shouldStopRecording,
  playAudioBlob,
  SpeechPlayer,
  VOICE_LEVEL_THRESHOLD,
} from "../voice";

interface LoopStatusResponse {
  approvals?: unknown;
  run_id: string;
  state: string;
  rounds: number | null;
  tool_calls: number | null;
  cost_usd: number | null;
  activity?: string;
  stop_reason?: string | null;
  last_text?: string;
}

interface SlashCommand {
  cmd: string;
  desc: string;
  run: (arg: string) => void | Promise<void>;
}

type VoiceMode = "once" | "loop" | "wake";

const CHAT_STATE_KEY = "bauer.chatState.v1";
interface StoredChatState {
  messages: Message[];
  sessionId: string;
  projectContext?: ChatProjectContext;
}

function loadChatState(): StoredChatState {
  const running = currentChatTurn();
  if (running) return running;
  try {
    const raw = localStorage.getItem(CHAT_STATE_KEY);
    if (!raw) return { messages: [], sessionId: "" };
    const parsed = JSON.parse(raw) as { messages?: Message[]; sessionId?: string; projectContext?: unknown };
    const projectContext = parseChatProjectContext(parsed.projectContext);
    const isPublicMessage = (message: Message) => {
      const candidate = message as Message & {
        type?: string;
        kind?: string;
        visibility?: string;
        tool_calls?: unknown;
      };
      const hiddenKinds = new Set(["tool", "tool_result", "system", "developer", "internal", "debug", "trace", "event", "command", "analysis"]);
      return (candidate.role === "user" || candidate.role === "assistant")
        && ![candidate.type, candidate.kind].some((kind) => hiddenKinds.has(String(kind || "").toLowerCase()))
        && !["internal", "private", "hidden"].includes(String(candidate.visibility || "").toLowerCase())
        && candidate.tool_calls == null;
    };
    return {
      messages: Array.isArray(parsed.messages)
        ? parsed.messages
          .filter((m) => m && isPublicMessage(m))
          .map((m, index, messages) => {
            const { approval: legacyApproval, approvals } = m as Message & { approval?: unknown };
            const candidate = m as Message & { toolActivities?: unknown[]; toolActivityCount?: unknown };
            const toolActivities = Array.isArray(candidate.toolActivities)
              ? candidate.toolActivities.map(sanitizeToolActivity).filter((activity): activity is ToolActivity => activity !== null).slice(-20)
              : undefined;
            return {
              ...m,
              approvals: restoreApprovals(approvals, legacyApproval),
              text: m.role === "assistant" && typeof m.text === "string" && messages[index - 1]?.role === "user"
                ? stripLeakedActivityPrefix(m.text, parsed.sessionId || "", messages[index - 1].text) : m.text,
              streaming: false,
              toolActivities,
              toolActivityCount: typeof candidate.toolActivityCount === "number"
                ? Math.max(candidate.toolActivityCount, toolActivities?.length ?? 0)
                : toolActivities?.length,
            };
          })
        : [],
      sessionId: typeof parsed.sessionId === "string" ? parsed.sessionId : "",
      projectContext: projectContext?.session_id === (parsed.sessionId || null) ? projectContext : undefined,
    };
  } catch {
    return { messages: [], sessionId: "" };
  }
}

function persistChatState(state: StoredChatState): void {
  const cleanMessages = state.messages.map((message) => ({
    ...message, text: redactLocalText(message.text), streaming: false,
  }));
  try {
    localStorage.setItem(CHAT_STATE_KEY, JSON.stringify({
      messages: cleanMessages, sessionId: state.sessionId, projectContext: state.projectContext,
    }));
  } catch { /* storage unavailable/full; the mounted chat can still finish */ }
}

export default function Chat() {
  const initialState = useRef(loadChatState());
  const [messages, setMessages] = useState<Message[]>(initialState.current.messages);
  const [input, setInput] = useState("");
  const approvalRequests = useRef(new Set<string>());
  const [busy, setBusy] = useState(Boolean(currentChatTurn()?.busy));
  const [sessionId, setSessionId] = useState<string>(initialState.current.sessionId);
  const [projectContext, setProjectContext] = useState<ChatProjectContext | null>(initialState.current.projectContext ?? null);
  const [contextStatus, setContextStatus] = useState<"loading" | "ready" | "unavailable">(
    currentChatTurn()?.projectContext ? "ready" : "loading",
  );
  const [contextRefresh, setContextRefresh] = useState(0);
  const contextLoader = useRef(new ChatContextLoader());
  const [activityState, setActivityState] = useState(chatActivityStore.current());
  const [activityRefresh, setActivityRefresh] = useState(0);
  const [palIdx, setPalIdx] = useState(0);
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [voiceStatus, setVoiceStatus] = useState("");
  // HUD (plano 028 F5) — o mesmo painel de instrumentos do terminal.
  const [hud, setHud] = useState<HudData>({ provider: "", model: "" });
  const endRef = useRef<HTMLDivElement>(null);
  const navigate = useNavigate();
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const speechRef = useRef(new SpeechPlayer((text) => api.audio("/speak", { text }), playAudioBlob));
  const voiceModeRef = useRef<VoiceMode>("once");
  const recordingRef = useRef(false);
  const transcribingRef = useRef(false);
  const busyRef = useRef(Boolean(currentChatTurn()?.busy));
  const mountedRef = useRef(false);
  const voiceRestartTimerRef = useRef<number | null>(null);
  const voiceMonitorRef = useRef<number | null>(null);
  const voiceAudioContextRef = useRef<AudioContext | null>(null);
  const voiceStreamRef = useRef<MediaStream | null>(null);
  const [voiceMode, setVoiceMode] = useState<VoiceMode>("once");

  const scroll = () => requestAnimationFrame(() => endRef.current?.scrollIntoView({ behavior: "smooth" }));

  useEffect(() => {
    if (!currentChatTurn()?.busy) persistChatState({ messages, sessionId, projectContext: projectContext ?? undefined });
  }, [messages, sessionId, projectContext]);

  useEffect(() => {
    mountedRef.current = true;
    const unsubscribe = subscribeChatTurn((state: ChatTurnState) => {
      contextLoader.current.invalidate();
      if (state.projectContext) {
        setProjectContext(state.projectContext);
        setContextStatus("ready");
      } else if (state.busy) {
        setProjectContext(null);
        setContextStatus("loading");
      }
      setMessages(state.messages);
      setSessionId(state.sessionId);
      busyRef.current = state.busy;
      setBusy(state.busy);
      setHud((hud) => ({ ...hud, live: state.busy, tokensPerSecond: state.tokensPerSecond, turnModel: state.turnModel }));
      scroll();
    });
    return () => { mountedRef.current = false; unsubscribe(); };
  }, []);

  useEffect(() => {
    const loader = contextLoader.current;
    loader.reset(sessionId);
    // The running turn's SSE metadata is authoritative until it finishes.
    if (busy) return () => loader.invalidate();
    setContextStatus("loading");
    setProjectContext((context) => context?.session_id === (sessionId || null) ? context : null);
    let disposed = false;
    const refresh = async () => {
      if (currentChatTurn()?.busy) return;
      const result = await loader.load();
      if (!result || disposed) return;
      setProjectContext(result.context);
      setContextStatus(result.unavailable ? "unavailable" : "ready");
    };
    void refresh();
    const timer = window.setInterval(() => { if (!document.hidden) void refresh(); }, 15000);
    window.addEventListener("focus", refresh);
    return () => {
      disposed = true;
      loader.invalidate();
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
    };
  }, [sessionId, busy, contextRefresh]);

  useEffect(() => chatActivityStore.subscribe(setActivityState), []);

  useEffect(() => {
    chatActivityStore.selectSession(sessionId);
    if (!sessionId) return;
    let disposed = false;
    let cycle = 0;
    let timer: number | undefined;
    const refresh = async () => {
      const startedAt = ++cycle;
      if (timer !== undefined) window.clearTimeout(timer);
      if (disposed) return;
      if (!document.hidden) await chatActivityStore.refresh();
      if (!disposed && startedAt === cycle) timer = window.setTimeout(refresh, activityPollDelay(chatActivityStore.current(), busyRef.current));
    };
    const resume = () => { if (!document.hidden) void refresh(); };
    void refresh();
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
    return () => {
      disposed = true;
      cycle += 1;
      chatActivityStore.invalidate();
      if (timer !== undefined) window.clearTimeout(timer);
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [sessionId, busy, contextRefresh, activityRefresh]);

  // Pedido cortado (reinício do Bauer, rede): busca o que o servidor gravou.
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  useEffect(() => {
    if (busy) return;
    let disposed = false;
    const before = messagesRef.current;
    recoverMessages(before, sessionId, activityState).then((recovered) => {
      if (disposed || !recovered || messagesRef.current !== before) return;
      if (JSON.stringify(recovered) === JSON.stringify(before)) return;
      setMessages(recovered);
      scroll();
    }).catch(() => { /* a próxima atualização da atividade tenta de novo */ });
    return () => { disposed = true; };
  }, [activityState, busy, sessionId]);

  useEffect(() => {
    scroll();
  }, []);

  useEffect(() => {
    const speech = speechRef.current;
    return () => speech.stop();
  }, []);

  function appendInfo(text: string) {
    setMessages((m) => [...m, { role: "assistant", text }]);
    scroll();
  }
  function resetSession() {
    if (currentChatTurn()?.busy) return;
    contextLoader.current.invalidate();
    chatActivityStore.selectSession("", true);
    setProjectContext(null);
    setContextStatus("loading");
    setContextRefresh((revision) => revision + 1);
    setMessages([]);
    setSessionId("");
    try { localStorage.removeItem(CHAT_STATE_KEY); } catch { /* storage unavailable */ }
  }

  // ── Modo autônomo (/loop no serve) ────────────────────────────────────────
  // POST /loop dispara o laço em background no servidor; aqui só acompanhamos
  // por polling (GET /loop/{run_id}) e atualizamos o card da mensagem.
  const loopPollers = useRef<Map<string, number>>(new Map());

  function updateLoopMessage(runId: string, patch: (m: Message) => void) {
    setMessages((msgs) => {
      const copy = [...msgs];
      for (let i = copy.length - 1; i >= 0; i--) {
        if (copy[i].loop?.runId === runId) {
          const clone = { ...copy[i], loop: { ...copy[i].loop! } };
          patch(clone);
          copy[i] = clone;
          break;
        }
      }
      return copy;
    });
  }

  function stopPolling(runId: string) {
    const t = loopPollers.current.get(runId);
    if (t !== undefined) { window.clearInterval(t); loopPollers.current.delete(runId); }
  }

  function pollLoop(runId: string) {
    if (loopPollers.current.has(runId)) return;
    const timer = window.setInterval(async () => {
      try {
        const s = await api.get<LoopStatusResponse>(`/loop/${runId}`);
        updateLoopMessage(runId, (m) => {
          m.loop!.state = s.state;
          m.loop!.rounds = s.rounds ?? m.loop!.rounds;
          m.loop!.toolCalls = s.tool_calls ?? m.loop!.toolCalls;
          m.loop!.costUsd = s.cost_usd ?? m.loop!.costUsd;
          m.loop!.activity = s.activity ?? "";
          m.loop!.stopReason = s.stop_reason ?? null;
          // texto parcial ao vivo (feedback durante a rodada) + final no fim
          if (s.last_text) m.text = s.last_text;
          m.approvals = mergeLoopApprovals(m.approvals, s.approvals);
          m.streaming = loopIsActive(s.state);
          m.approvalTurnEnded = !loopIsActive(s.state);
        });
        if (!loopIsActive(s.state)) stopPolling(runId);
      } catch {
        /* serve fora do ar? tenta de novo no próximo tick */
      }
    }, 2000);
    loopPollers.current.set(runId, timer);
  }

  async function startLoop(goal: string) {
    if (!goal.trim()) {
      appendInfo("Uso: /loop OBJETIVO — ex: /loop construa o site conforme o SPEC, não pare até concluir");
      return;
    }
    setMessages((m) => [...m, { role: "user", text: `/loop ${goal}` }]);
    try {
      const r = await api.post<{ run_id: string; session_id: string; limits: Record<string, number> }>(
        "/loop", { message: goal, ...(sessionId ? { session_id: sessionId } : {}) },
      );
      setSessionId(r.session_id);
      setActivityRefresh((revision) => revision + 1);
      setMessages((m) => [...m, {
        role: "assistant", text: "", streaming: true,
        loop: { runId: r.run_id, state: "running", rounds: 0, toolCalls: 0, costUsd: 0 },
      }]);
      scroll();
      pollLoop(r.run_id);
    } catch (e) {
      appendInfo(`[Erro ao iniciar o loop: ${e}]`);
    }
  }

  async function stopLoop(runId: string) {
    try {
      await api.post(`/loop/${runId}/stop`);
      updateLoopMessage(runId, (m) => { m.loop!.state = "stopping"; });
    } catch (e) {
      appendInfo(`[Erro ao parar o loop: ${e}]`);
    }
  }

  // Retoma o acompanhamento de loops que ficaram rodando (reload da página):
  // o GET /loop/{id} responde mesmo pós-restart (cai no Run persistido).
  useEffect(() => {
    for (const m of initialState.current.messages) {
      if (m.loop && loopIsActive(m.loop.state)) {
        pollLoop(m.loop.runId);
      }
    }
    const pollers = loopPollers.current;
    return () => { pollers.forEach((t) => window.clearInterval(t)); pollers.clear(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // The initial status retries until available; later selections are broadcast
  // by switches and the application's existing status polling.
  useEffect(() => {
    let vivo = true;
    let timer = 0;

    const tentar = () => {
      refreshModelSelection()
        .then((s) => {
          if (!vivo || !s?.model) return;
          setHud((h) => ({ ...h, model: s.model, provider: s.provider || "" }));
          window.clearInterval(timer);   // conseguiu: para de tentar
        })
        .catch(() => { /* serve offline/429: tenta de novo no próximo tick */ });
    };

    const selected = (event: Event) => {
      const selection = (event as CustomEvent<ModelSelection>).detail;
      setHud((hud) => ({ ...hud, ...selection, turnModel: undefined }));
    };
    window.addEventListener(MODEL_SELECTION_EVENT, selected);

    tentar();
    timer = window.setInterval(tentar, 8000);
    return () => {
      vivo = false;
      window.clearInterval(timer);
      window.removeEventListener(MODEL_SELECTION_EVENT, selected);
    };
  }, []);

  // ── Comandos de barra (paridade com o menu "/" do Telegram) ───────────────
  const COMMANDS: SlashCommand[] = [
    { cmd: "/start", desc: "Menu inicial", run: () => appendInfo(helpText()) },
    { cmd: "/help", desc: "Ajuda e comandos disponíveis", run: () => appendInfo(helpText()) },
    {
      cmd: "/status",
      desc: "Modelo, contexto e sessão atual",
      run: async () => {
        try {
          const s = await api.get<{ model: string; provider: string; context_tokens: number; tools: string[]; auth_enabled: boolean }>("/status");
          const g = await api.get<{ running: boolean; telegram: boolean }>("/api/gateway/status").catch(() => null);
          appendInfo(
            `📊 Status\n` +
            `• provider: ${s.provider || "(default)"}\n` +
            `• modelo: ${s.model}\n` +
            `• contexto: ${s.context_tokens} tokens\n` +
            `• tools: ${s.tools.length}\n` +
            `• auth: ${s.auth_enabled ? "habilitada" : "desabilitada"}\n` +
            `• gateway: ${g?.running ? "online" : "offline"}\n` +
            `• sessão: ${sessionId ? sessionId.slice(0, 8) : "(nova)"}`
          );
        } catch (e) {
          appendInfo(`[Erro ao obter status: ${e}]`);
        }
      },
    },
    {
      cmd: "/listen",
      desc: "Iniciar ou parar a conversa por voz",
      run: () => toggleRecording("once"),
    },
    {
      cmd: "/listen loop",
      desc: "Conversação contínua por voz (diga 'parar' para encerrar)",
      run: () => toggleRecording("loop"),
    },
    {
      cmd: "/listen wake",
      desc: "Escuta contínua após a palavra 'bauer'",
      run: () => toggleRecording("wake"),
    },
    {
      cmd: "/wake",
      desc: "Ativar escuta pela palavra 'bauer'",
      run: () => toggleRecording("wake"),
    },
    {
      cmd: "/wake stop",
      desc: "Parar a escuta contínua",
      run: () => stopVoiceMode(),
    },
    {
      cmd: "/model",
      desc: "Trocar modelo (ex: /model auto ou /model openai gpt-6-luna)",
      run: async (arg) => {
        if (!arg) { navigate("/models"); return; }
        // Suporta "/model PROVIDER MODEL_ID" para trocar provider junto
        const parts = arg.trim().split(/\s+/);
        const provider = parts.length >= 2 ? parts[0] : "";
        const model = parts.length >= 2 ? parts.slice(1).join(" ") : parts[0];
        try {
          if (arg.trim().toLowerCase() === "auto") {
            await selectAutomatic();
            appendInfo("✅ Modelo automático: cada pedido usa o modelo do seu nível de dificuldade.");
            return;
          }
          await switchModel(model, provider);
          appendInfo(`✅ Modelo trocado para \`${model}\`${provider ? ` (${provider})` : ""}.`);
        } catch (e) {
          appendInfo(`[Erro ao trocar modelo: ${e}]`);
        }
      },
    },
    {
      cmd: "/provider",
      desc: "Ver providers disponíveis ou filtrar modelos por provider",
      run: async (arg) => {
        if (arg) { navigate(`/models?provider=${encodeURIComponent(arg)}`); return; }
        try {
          const r = await api.get<{ providers: string[] }>("/api/models/providers");
          appendInfo(`Providers disponíveis:\n${r.providers.join(", ")}\n\nUse /provider NOME para ver modelos, ou /model PROVIDER MODEL para trocar.`);
        } catch (e) {
          appendInfo(`[Erro: ${e}]`);
        }
      },
    },
    { cmd: "/tasks", desc: "Tarefas do kanban do workspace", run: () => navigate("/kanban") },
    {
      cmd: "/loop",
      desc: "Modo autônomo: trabalha sozinho até concluir (ex: /loop construa o site do SPEC)",
      run: (arg) => startLoop(arg),
    },
    { cmd: "/new", desc: "Conversa nova (apaga o histórico)", run: () => resetSession() },
    { cmd: "/clear", desc: "O mesmo que /new", run: () => resetSession() },
  ];

  function helpText(): string {
    return "Comandos disponíveis:\n" + COMMANDS.map((c) => `${c.cmd} — ${c.desc}`).join("\n");
  }

  // Paleta visível quando a mensagem começa com "/". Filtra pelo que foi digitado.
  const typed = input.startsWith("/") ? input.slice(1).split(" ")[0].toLowerCase() : null;
  const matches = typed !== null ? COMMANDS.filter((c) => c.cmd.slice(1).startsWith(typed)) : [];
  const showPalette = typed !== null && matches.length > 0 && !busy;
  const selIdx = Math.min(palIdx, matches.length - 1);

  function execCommand(c: SlashCommand) {
    const arg = input.slice(c.cmd.length).trim();
    setInput("");
    setPalIdx(0);
    void c.run(arg);
  }

  async function playResponseAudio(text: string): Promise<void> {
    if (!text.trim()) return;
    try {
      await speechRef.current.speak(text, () => {
        setVoiceStatus("O áudio parou antes do fim; a resposta completa está no texto.");
      });
    } catch {
      // O servidor continua sendo a primeira opção. Em instalações sem
      // provider TTS, a Web Speech API mantém a conversa audível no browser.
      if (speakBrowserFallback(text)) {
        setVoiceStatus("Falando pelo navegador…");
      } else {
        setVoiceStatus("Resposta disponível em texto; áudio indisponível.");
      }
    }
  }

  async function decideApproval(card: ApprovalCard, action: "approve" | "deny", scope: ApprovalScope = "once") {
    await submitApprovalDecision(card, action, scope, approvalRequests.current, api.post, (id, patch) => {
      updateChatApproval(id, patch);
      setMessages((current) => current.map((message) => {
        if (!Object.prototype.hasOwnProperty.call(message.approvals ?? {}, id)) return message;
        const approvals = updateApprovalRequest(message.approvals, id, patch);
        return { ...message, approvals };
      }));
    });
  }

  async function send(overrideText?: string, options?: { speak?: boolean }) {
    const text = (overrideText ?? input).trim();
    if (!text) return;
    const pending = messages.flatMap((m) => Object.values(m.approvals ?? {}).filter((a) => a.status === "pending"));
    if (["confirmo", "confirmar", "aprovo", "aprovado", "pode executar", "sim, aprovo", "sim aprovo", "sim, pode executar", "sim pode executar"].includes(text.trim().toLocaleLowerCase("pt-BR")) && pending.length === 1) {
      setInput("");
      await decideApproval(pending[0], "approve", canApproveRun(pending[0]) ? "run" : "once");
      return;
    }
    if (busy) return;
    // Um comando com barra SEMPRE roteia pro seu handler — mesmo quando a
    // paleta não está visível ou o envio veio do botão (avião). Sem isto,
    // `/loop …` escorregava pro /stream e estourava o timeout de 300s em vez
    // de disparar o loop assíncrono. A paleta é só um atalho, não a única via.
    if (text.startsWith("/")) {
      const normalized = text.toLowerCase();
      const cmd = [...COMMANDS]
        .sort((a, b) => b.cmd.length - a.cmd.length)
        .find((c) => {
          const name = c.cmd.toLowerCase();
          return normalized === name || normalized.startsWith(name + " ");
        });
      if (cmd) {
        setInput("");
        setPalIdx(0);
        void cmd.run(text.slice(cmd.cmd.length).trim());
        return;
      }
    }
    setInput("");
    setHud((hud) => ({ ...hud, tokensPerSecond: undefined, turnModel: undefined, live: true }));
    const responseText = await runChatTurn({ messages, sessionId }, text, persistChatState);
    if (options?.speak && mountedRef.current) await playResponseAudio(responseText);
  }

  function stopVoiceMonitor() {
    if (voiceMonitorRef.current !== null) {
      window.cancelAnimationFrame(voiceMonitorRef.current);
      voiceMonitorRef.current = null;
    }
    const context = voiceAudioContextRef.current;
    voiceAudioContextRef.current = null;
    if (context) void context.close().catch(() => { /* já pode estar fechado */ });
  }

  function stopVoiceMode() {
    voiceModeRef.current = "once";
    setVoiceMode("once");
    setVoiceStatus("Escuta pausada.");
    speechRef.current.stop();
    if (voiceRestartTimerRef.current !== null) {
      window.clearTimeout(voiceRestartTimerRef.current);
      voiceRestartTimerRef.current = null;
    }
    stopVoiceMonitor();
    voiceStreamRef.current?.getTracks().forEach((track) => track.stop());
    voiceStreamRef.current = null;
    if (recordingRef.current) recorderRef.current?.stop();
  }

  // ── Microfone: grava até silêncio, transcreve e envia ─────────────────────
  async function beginRecording() {
    if (recordingRef.current || busyRef.current || transcribingRef.current) return;
    try {
      const stream = await requestMicrophone();
      const mime = MediaRecorder.isTypeSupported("audio/webm") ? "audio/webm" : "";
      const recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
      const audioContext = voiceAudioContextRef.current ?? new AudioContext();
      voiceAudioContextRef.current = audioContext;
      await audioContext.resume().catch(() => { /* alguns browsers já iniciam ativo */ });
      const analyser = audioContext.createAnalyser();
      analyser.fftSize = 2048;
      const source = audioContext.createMediaStreamSource(stream);
      source.connect(analyser);
      const samples = new Uint8Array(analyser.fftSize);
      const startedAt = performance.now();
      let heardSpeech = false;
      let lastSoundAt = startedAt;

      chunksRef.current = [];
      recorder.ondataavailable = (e) => { if (e.data.size > 0) chunksRef.current.push(e.data); };
      recorder.onstop = async () => {
        source.disconnect();
        stopVoiceMonitor();
        stream.getTracks().forEach((t) => t.stop());
        if (voiceStreamRef.current === stream) voiceStreamRef.current = null;
        recordingRef.current = false;
        setRecording(false);
        const blob = new Blob(chunksRef.current, { type: mime || "audio/webm" });
        // O VAD encerra o ciclo após alguns segundos sem voz. O MediaRecorder
        // ainda produz um WebM com ruído/silêncio, mas não há motivo para
        // enviar esse arquivo ao provider STT.
        const mode = voiceModeRef.current;
        try {
          if (blob.size === 0 || !heardSpeech) {
            setVoiceStatus(mode === "wake" ? "Escutando — diga 'bauer' + o comando." : "Pode falar novamente.");
            return;
          }
          transcribingRef.current = true;
          setTranscribing(true);
          setVoiceStatus("Transcrevendo sua fala…");
          const r = await api.upload<{ transcript: string; provider: string }>("/transcribe", blob, "voice.webm");
          let spoken = r.transcript?.trim() || "";
          if (mode !== "once" && isVoiceStop(spoken)) {
            stopVoiceMode();
            return;
          }
          if (mode === "wake") {
            const command = extractWakeCommand(spoken);
            if (command === null) return;
            spoken = command;
            if (isVoiceStop(spoken)) {
              stopVoiceMode();
              return;
            }
          }
          if (spoken) {
            setVoiceStatus("Bauer está respondendo…");
            await send(spoken, { speak: true });
          }
        } catch (e) {
          if (!isNoSpeechError(e)) {
            appendInfo(`[Erro na transcrição: ${e}]`);
          }
        } finally {
          transcribingRef.current = false;
          setTranscribing(false);
          if (voiceModeRef.current !== "once") {
            setVoiceStatus(
              voiceModeRef.current === "wake"
                ? "Escutando — diga 'bauer' + o comando."
                : "Pode falar novamente.",
            );
            voiceRestartTimerRef.current = window.setTimeout(() => {
              voiceRestartTimerRef.current = null;
              void beginRecording();
            }, 200);
          } else {
            setVoiceStatus("Pode falar novamente.");
            voiceAudioContextRef.current = null;
          }
        }
      };
      recorderRef.current = recorder;
      voiceStreamRef.current = stream;
      recorder.start();
      recordingRef.current = true;
      setRecording(true);
      setVoiceStatus(
        voiceModeRef.current === "wake"
          ? "Escutando — diga 'bauer' + o comando."
          : "Pode falar agora — paro automaticamente quando você terminar.",
      );

      const monitor = () => {
        if (!recordingRef.current || recorderRef.current !== recorder) return;
        analyser.getByteTimeDomainData(samples);
        let sum = 0;
        for (const sample of samples) {
          const centered = (sample - 128) / 128;
          sum += centered * centered;
        }
        const level = Math.sqrt(sum / samples.length);
        const now = performance.now();
        if (level >= VOICE_LEVEL_THRESHOLD) {
          heardSpeech = true;
          lastSoundAt = now;
        }
        const silentFor = now - lastSoundAt;
        const noSpeechFor = now - startedAt;
        if (shouldStopRecording({ heardSpeech, silentForMs: silentFor, noSpeechForMs: noSpeechFor })) {
          setVoiceStatus("Processando sua voz…");
          recorder.stop();
          return;
        }
        voiceMonitorRef.current = window.requestAnimationFrame(monitor);
      };
      voiceMonitorRef.current = window.requestAnimationFrame(monitor);
    } catch (e) {
      appendInfo(`[Não consegui acessar o microfone: ${e}]`);
      setVoiceStatus("Microfone indisponível.");
    }
  }

  async function toggleRecording(mode: VoiceMode = "once") {
    speechRef.current.stop(); // clicar no microfone também cala o Bauer
    if (mode !== "once") {
      voiceModeRef.current = mode;
      setVoiceMode(mode);
    } else if (!recordingRef.current) {
      voiceModeRef.current = "once";
      setVoiceMode("once");
    }
    if (recordingRef.current) {
      if (mode === "once") stopVoiceMode();
      return;
    }
    if (busyRef.current || transcribingRef.current) return;
    await beginRecording();
  }

  function onKey(e: React.KeyboardEvent) {
    if (showPalette) {
      if (e.key === "ArrowDown") { e.preventDefault(); setPalIdx((i) => (Math.min(i, matches.length - 1) + 1) % matches.length); return; }
      if (e.key === "ArrowUp") { e.preventDefault(); setPalIdx((i) => (Math.min(i, matches.length - 1) + matches.length - 1) % matches.length); return; }
      if (e.key === "Tab") { e.preventDefault(); setInput(matches[selIdx].cmd + " "); setPalIdx(0); return; }
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); execCommand(matches[selIdx]); return; }
      if (e.key === "Escape") { e.preventDefault(); setInput(""); return; }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  }

  const contextDescription = projectContext ? chatContextDescription(projectContext) : null;

  return (
    <div className="main chat-main">
      <div className="page-head">
        <i className="ti ti-message-2 head-icon" />
        <span className="title">Chat</span>
        {sessionId && <span className="sub mono">· {sessionId.slice(0, 8)}</span>}
        <div className="spacer" />
        <Hud data={hud} />
        <button className="btn" onClick={resetSession} disabled={busy}>
          <i className="ti ti-plus" /> Nova sessão
        </button>
      </div>

      <div className="chat-project-context" aria-label="Contexto do projeto" aria-live="polite">
        <i className="ti ti-folders" aria-hidden="true" />
        <div className="chat-project-details">
          {contextStatus === "ready" && projectContext && contextDescription ? (
            <>
              <div className="chat-project-title">
                <strong>{projectContext.project?.name ?? "Sem projeto vinculado"}</strong>
                <span className="tag accent">{contextDescription.label}</span>
              </div>
              <div className="chat-project-path mono" title={projectContext.workspace}>{projectContext.workspace}</div>
              {contextDescription.warning && <div className="chat-project-warning">{contextDescription.warning}</div>}
            </>
          ) : (
            <span className="chat-project-status">
              {contextStatus === "loading" ? "Consultando projeto e workspace do chat…" : "Projeto e workspace indisponíveis. Tentando consultar novamente…"}
            </span>
          )}
        </div>
        <button className="btn" onClick={() => navigate("/projects")} title="Selecionar o projeto para uma nova sessão">
          Projetos <i className="ti ti-arrow-right" aria-hidden="true" />
        </button>
      </div>

      <ChatActivityPanel state={activityState.sessionId === sessionId ? activityState : {
        sessionId, snapshot: null, status: sessionId ? "loading" : "awaiting",
      }} />

      <div className="content">
        {messages.length === 0 && (
          <div className="empty">Comece uma conversa com o Bauer. Digite <span className="mono">/</span> para ver os comandos.</div>
        )}
        <div className="msgs">
          {messages.map((m, i) => (
            <div className="msg" key={i}>
              <div className={"avatar " + (m.role === "user" ? "user" : "bot")}>
                {m.role === "user" ? "HF" : <i className={"ti ti-bolt" + (m.streaming ? " spin" : "")} />}
              </div>
              <div style={{ flex: 1, minWidth: 0 }}>
                <div className="row" style={{ marginBottom: 4 }}>
                  <span className="who">{m.role === "user" ? "Henrique" : "Bauer"}</span>
                  {m.streaming && <span className="when blink" style={{ color: "var(--accent)" }}>gerando…</span>}
                </div>
                {m.loop && (
                  <div className={"loopcall" + (m.loop.state === "running" ? " running" : "")}>
                    <i className={"ti ti-refresh" + (m.loop.state === "running" || m.loop.state === "stopping" ? " spin" : "")}
                       style={{ color: "var(--accent)" }} />
                    <span className="lname">
                      <strong>
                        {m.loop.state === "running" ? "Modo autônomo"
                          : m.loop.state === "waiting_approval" ? "Aguardando aprovação"
                          : m.loop.state === "stopping" ? "Parando…"
                          : m.loop.state === "completed" ? "Concluído"
                          : m.loop.state === "limit" ? "Limite atingido"
                          : m.loop.state === "stopped" ? "Parado"
                          : "Falhou"}
                      </strong>
                      {" · "}rodada {m.loop.rounds} · custo ${m.loop.costUsd.toFixed(3)}
                      {m.loop.stopReason && m.loop.state !== "completed" && (
                        <span className="mono"> · {m.loop.stopReason}</span>
                      )}
                      {m.loop.state === "limit" && (
                        <div className="lhint">
                          Não é erro — o guardrail de segurança parou aqui. Para ir além,
                          aumente <span className="mono">loop:</span> no config.yaml
                          (ex.: <span className="mono">max_cost_usd: 10</span>,
                          {" "}<span className="mono">max_tool_calls: 500</span>) e rode de novo.
                        </div>
                      )}
                    </span>
                    {(m.loop.state === "running") && (
                      <button className="loop-stop" onClick={() => stopLoop(m.loop!.runId)}
                              title="Parar o loop (a rodada corrente termina)">
                        <i className="ti ti-player-stop" /> parar
                      </button>
                    )}
                  </div>
                )}
                {Boolean(m.toolActivities?.length) && (
                  <div className="tool-activity-list" aria-label="Ferramentas chamadas" aria-live={m.streaming ? "polite" : "off"}>
                    <div className="tool-activity-heading">
                      <i className="ti ti-tool" aria-hidden="true" />
                      Ferramentas chamadas · {m.toolActivityCount ?? m.toolActivities!.length}
                    </div>
                    {(m.toolActivityCount ?? 0) > (m.toolActivities?.length ?? 0) && (
                      <div className="tool-activity-older">+ {(m.toolActivityCount ?? 0) - (m.toolActivities?.length ?? 0)} anteriores</div>
                    )}
                    {m.toolActivities!.map((activity, index) => {
                      const active = Boolean(m.streaming) && index === m.toolActivities!.length - 1;
                      const timedOut = !m.streaming && index === m.toolActivities!.length - 1 && m.text.includes("⏱ Essa tarefa passou de");
                      return (
                        <div className={"toolcall" + (active ? " active" : "")} key={`${activity.name}-${index}`}>
                          <i className={"ti ti-" + activity.icon + (active ? " spin" : "")} aria-hidden="true" />
                          <span className="tlabel">{activity.label}</span>
                          <span className="tname">{activity.name}</span>
                          {active && <span className="toolcall-state">em execução</span>}
                          {timedOut && <span className="toolcall-state">estado não confirmado</span>}
                        </div>
                      );
                    })}
                  </div>
                )}
                {m.role === "user" ? (
                  <div className="text" style={{ whiteSpace: "pre-wrap" }}>{m.text}</div>
                ) : (
                  <div className="text">
                    {Object.values(m.approvals ?? {}).map((approval) => (
                      <div className="approval-card" aria-live="polite" aria-busy={approval.submitting || false} key={approval.id}>
                        <div className="approval-card-head">
                          <i className="ti ti-shield-question" aria-hidden="true" />
                          <strong>{approval.status === "pending" ? "Aprovação necessária" : "Aprovação"}</strong>
                          {approval.risk_level && <span className="tag accent">{approval.risk_level}</span>}
                        </div>
                        <div className="approval-card-operation mono">{approval.operation} · {approval.tool_name}</div>
                        {approval.summary && <div className="approval-card-summary">{approval.summary}</div>}
                        <div className="approval-card-reason">{approval.reason}</div>
                        {approval.status === "pending" && (
                          <div className="row approval-card-actions">
                            <button className="btn primary" disabled={approval.submitting} onClick={() => void decideApproval(approval, "approve", canApproveRun(approval) ? "run" : "once")}>
                              <i className="ti ti-check" /> {canApproveRun(approval) ? "Aprovar tarefa" : "Aprovar"}
                            </button>
                            {canApproveRun(approval) && (
                              <button className="btn" disabled={approval.submitting} onClick={() => void decideApproval(approval, "approve", "always")}>
                                Permitir sempre este comando (allowlist)
                              </button>
                            )}
                            {canApproveRun(approval) && (
                              <button className="btn" disabled={approval.submitting} onClick={() => void decideApproval(approval, "approve", "once")}>
                                <i className="ti ti-checks" /> Somente este comando
                              </button>
                            )}
                            <button className="btn" disabled={approval.submitting} onClick={() => void decideApproval(approval, "deny")}>
                              <i className="ti ti-x" /> Negar
                            </button>
                          </div>
                        )}
                        {((approval.status === "pending" && canApproveRun(approval)) || approval.scope === "run") && (
                          <div className="muted approval-card-status">Aprovar tarefa ou digitar “confirmo” autoriza os comandos desta execução. Bloqueios de segurança continuam ativos; novas tarefas exigem outra aprovação.</div>
                        )}
                        <div className="muted approval-card-status">{approvalStatusText(approval, Boolean(m.streaming), m.approvalTurnEnded)}</div>
                        {approval.error && <div className="approval-card-error" role="alert">{approval.error}</div>}
                      </div>
                    ))}
                    <Markdown text={m.text} />
                    {m.streaming && <span className="blink">▍</span>}
                  </div>
                )}
              </div>
            </div>
          ))}
        </div>
        <div ref={endRef} />
      </div>

      <div className="composer" style={{ position: "relative" }}>
        {showPalette && (
          <div className="slash-palette">
            {matches.map((c, i) => (
              <div
                key={c.cmd}
                className={"slash-item" + (i === selIdx ? " active" : "")}
                onMouseEnter={() => setPalIdx(i)}
                onMouseDown={(e) => { e.preventDefault(); execCommand(c); }}
              >
                <span className="slash-cmd mono">{c.cmd}</span>
                <span className="slash-desc">{c.desc}</span>
              </div>
            ))}
          </div>
        )}
        <ChatLiveStatus state={activityState} busy={busy} />
        {voiceStatus && (
          <div className={"voice-status" + (recording ? " active" : "")} aria-live="polite">
            <i className={"ti " + (recording ? "ti-microphone" : transcribing || busy ? "ti-loader-2 spin" : "ti-volume") } />
            <span>{voiceStatus}</span>
          </div>
        )}
        <div className="box">
          <textarea
            placeholder={
              recording
                ? voiceMode === "loop"
                  ? "Gravando em loop… diga 'parar' para encerrar"
                  : voiceMode === "wake"
                    ? "Aguardando 'bauer'… diga a palavra antes do comando"
                    : "Ouvindo… paro automaticamente quando você terminar"
                : "Mensagem para Bauer… (digite / para comandos · Enter envia · Shift+Enter quebra linha)"
            }
            value={input}
            rows={1}
            onChange={(e) => { setInput(e.target.value); setPalIdx(0); }}
            onKeyDown={onKey}
            disabled={busy || recording || transcribing}
          />
          <div
            className={"send-btn" + (recording ? " recording" : "")}
            onClick={() => toggleRecording("once")}
            title={recording ? "Parar e enviar agora" : voiceMode === "loop" ? "Iniciar conversa contínua" : "Gravar áudio"}
          >
            <i className={"ti " + (transcribing ? "ti-loader-2 spin" : recording ? "ti-player-stop" : "ti-microphone")} />
          </div>
          <div className="send-btn" onClick={() => send()}>
            <i className={"ti " + (busy ? "ti-loader-2 spin" : "ti-arrow-up")} />
          </div>
        </div>
      </div>
    </div>
  );
}
