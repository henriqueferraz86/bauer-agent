export const VOICE_SILENCE_MS = 1800;
export const VOICE_NO_SPEECH_TIMEOUT_MS = 15000;
export const VOICE_MAX_RECORDING_MS = 120000;
export const VOICE_LEVEL_THRESHOLD = 0.035;

export function requestMicrophone(): Promise<MediaStream> {
  const mediaDevices = globalThis.navigator?.mediaDevices;
  if (!mediaDevices || typeof mediaDevices.getUserMedia !== "function") {
    const insecureContext = typeof window !== "undefined" && !window.isSecureContext;
    throw new Error(
      insecureContext
        ? "O microfone exige um contexto seguro. Abra o Bauer em https:// ou em http://localhost."
        : "Este navegador não disponibilizou acesso ao microfone para o Bauer.",
    );
  }
  return mediaDevices.getUserMedia({ audio: true });
}

/**
 * Usa a fala nativa do navegador quando o servidor não tem provider TTS.
 * Retorna false sem lançar quando a Web Speech API não está disponível.
 */
export function speakBrowserFallback(text: string): boolean {
  const value = text.trim();
  const synthesis = globalThis.speechSynthesis;
  const Utterance = globalThis.SpeechSynthesisUtterance;
  if (!value || !synthesis || typeof synthesis.speak !== "function" || typeof Utterance !== "function") {
    return false;
  }
  try {
    synthesis.cancel();
    const utterance = new Utterance(value);
    utterance.lang = "pt-BR";
    const portugueseVoice = synthesis.getVoices().find((voice) => voice.lang.toLowerCase().startsWith("pt"));
    if (portugueseVoice) utterance.voice = portugueseVoice;
    synthesis.speak(utterance);
    return true;
  } catch {
    return false;
  }
}

export interface RecordingStopSample {
  heardSpeech: boolean;
  silentForMs: number;
  noSpeechForMs: number;
}

export function normalizeVoiceText(text: string): string {
  return text.normalize("NFD").replace(/[\u0300-\u036f]/g, "")
    .toLowerCase().replace(/[^\w\s]/g, " ").replace(/\s+/g, " ").trim();
}

export function isVoiceStop(text: string): boolean {
  return new Set(["parar", "pare", "cancelar"]).has(normalizeVoiceText(text));
}

export function extractWakeCommand(text: string): string | null {
  const folded = text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const index = folded.indexOf("bauer");
  if (index < 0) return null;
  const before = folded[index - 1];
  const after = folded[index + 5];
  if ((before && /[\w]/.test(before)) || (after && /[\w]/.test(after))) return null;
  return text.slice(index + 5).replace(/^[\s,;:!?-]+/, "").trim();
}

export function shouldStopRecording({
  heardSpeech,
  silentForMs,
  noSpeechForMs,
}: RecordingStopSample): boolean {
  return (
    (heardSpeech && silentForMs >= VOICE_SILENCE_MS) ||
    (!heardSpeech && noSpeechForMs >= VOICE_NO_SPEECH_TIMEOUT_MS) ||
    noSpeechForMs >= VOICE_MAX_RECORDING_MS
  );
}

export const SPEECH_FIRST_PART_CHARS = 300;
export const SPEECH_PART_CHARS = 900;

/** Divide a resposta em partes curtas; a primeira é menor para o som começar logo. */
export function splitSpeechText(
  text: string,
  first = SPEECH_FIRST_PART_CHARS,
  next = SPEECH_PART_CHARS,
): string[] {
  const parts: string[] = [];
  let rest = text.trim();
  while (rest) {
    const limit = parts.length ? next : first;
    let cut = rest.length;
    if (rest.length > limit) {
      const slice = rest.slice(0, limit);
      cut = slice.lastIndexOf("\n") + 1;
      for (const end of slice.matchAll(/[.!?…;:]\s/g)) cut = Math.max(cut, end.index + 1);
      if (cut < limit * 0.4) cut = Math.max(cut, slice.lastIndexOf(" "));
      if (cut <= 0) cut = /[\uD800-\uDBFF]$/.test(slice) ? limit - 1 : limit;
    }
    const part = rest.slice(0, cut).trim();
    // Só marcação ("---", cercas de código) não tem o que falar.
    if (/[\p{L}\p{N}]/u.test(part)) parts.push(part);
    rest = rest.slice(cut).trim();
  }
  return parts;
}

export interface SpeechPlayback {
  started: Promise<void>;
  ended: Promise<void>;
  stop: () => void;
}

/** Toca uma resposta em partes, preparando a próxima enquanto a atual é falada. */
export class SpeechPlayer {
  private run = 0;
  private current: SpeechPlayback | null = null;

  constructor(
    private readonly synthesize: (text: string) => Promise<Blob>,
    private readonly play: (audio: Blob) => SpeechPlayback,
  ) {}

  stop(): void {
    this.run += 1;
    this.current?.stop();
    this.current = null;
  }

  /** Resolve quando o som começa. Rejeita só se nada chegou a ser falado. */
  async speak(text: string, onCut: () => void): Promise<void> {
    this.stop();
    const run = this.run;
    const parts = splitSpeechText(text);
    if (!parts.length) return;
    const audio = await this.synthesize(parts[0]);
    if (run !== this.run) return;
    this.current = this.play(audio);
    await this.current.started;
    void this.continue(parts, run).catch(() => {
      if (run === this.run) onCut();
    });
  }

  private async continue(parts: string[], run: number): Promise<void> {
    for (const part of parts.slice(1)) {
      const next = this.synthesize(part).catch(() => this.synthesize(part));
      next.catch(() => { /* tratado no await abaixo */ });
      await this.current?.ended;
      if (run !== this.run) return;
      const audio = await next;
      if (run !== this.run) return;
      this.current = this.play(audio);
      await this.current.started;
    }
  }
}

export function playAudioBlob(blob: Blob): SpeechPlayback {
  const url = URL.createObjectURL(blob);
  const audio = new Audio(url);
  let finish: () => void = () => {};
  const ended = new Promise<void>((resolve) => { finish = resolve; });
  audio.onended = () => finish();
  audio.onerror = () => finish();
  void ended.then(() => URL.revokeObjectURL(url));
  return { started: audio.play(), ended, stop: () => { audio.pause(); finish(); } };
}
