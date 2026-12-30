import { describe, expect, it, vi } from "vitest";
import {
  extractWakeCommand,
  isVoiceStop,
  requestMicrophone,
  speakBrowserFallback,
  shouldStopRecording,
  SPEECH_FIRST_PART_CHARS,
  SPEECH_PART_CHARS,
  SpeechPlayback,
  SpeechPlayer,
  splitSpeechText,
  VOICE_MAX_RECORDING_MS,
  VOICE_NO_SPEECH_TIMEOUT_MS,
  VOICE_SILENCE_MS,
} from "./voice";

describe("microphone access", () => {
  it("reports when the browser hides mediaDevices", async () => {
    const originalNavigator = globalThis.navigator;
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: {},
    });
    try {
      expect(() => requestMicrophone()).toThrow("não disponibilizou acesso");
    } finally {
      Object.defineProperty(globalThis, "navigator", {
        configurable: true,
        value: originalNavigator,
      });
    }
  });

  it("delegates to the browser microphone API", async () => {
    const getUserMedia = vi.fn().mockResolvedValue("stream");
    const originalNavigator = globalThis.navigator;
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { mediaDevices: { getUserMedia } },
    });
    try {
      await expect(requestMicrophone()).resolves.toBe("stream");
      expect(getUserMedia).toHaveBeenCalledWith({ audio: true });
    } finally {
      Object.defineProperty(globalThis, "navigator", {
        configurable: true,
        value: originalNavigator,
      });
    }
  });
});

describe("browser speech fallback", () => {
  it("speaks in Brazilian Portuguese and cancels previous speech", () => {
    const speak = vi.fn();
    const cancel = vi.fn();
    const voice = { lang: "pt-BR", name: "Português" } as SpeechSynthesisVoice;
    const synthesis = { speak, cancel, getVoices: () => [voice] } as unknown as SpeechSynthesis;
    class FakeUtterance {
      lang = "";
      voice?: SpeechSynthesisVoice;
      constructor(public text: string) {}
    }
    const originalSynthesis = globalThis.speechSynthesis;
    const originalUtterance = globalThis.SpeechSynthesisUtterance;
    Object.defineProperty(globalThis, "speechSynthesis", { configurable: true, value: synthesis });
    Object.defineProperty(globalThis, "SpeechSynthesisUtterance", { configurable: true, value: FakeUtterance });
    try {
      expect(speakBrowserFallback("Olá, Bauer")).toBe(true);
      expect(cancel).toHaveBeenCalledOnce();
      expect(speak).toHaveBeenCalledOnce();
      expect(speak.mock.calls[0][0]).toMatchObject({ text: "Olá, Bauer", lang: "pt-BR", voice });
    } finally {
      Object.defineProperty(globalThis, "speechSynthesis", { configurable: true, value: originalSynthesis });
      Object.defineProperty(globalThis, "SpeechSynthesisUtterance", { configurable: true, value: originalUtterance });
    }
  });

  it("returns false when the browser has no speech API", () => {
    const originalSynthesis = globalThis.speechSynthesis;
    const originalUtterance = globalThis.SpeechSynthesisUtterance;
    Object.defineProperty(globalThis, "speechSynthesis", { configurable: true, value: undefined });
    Object.defineProperty(globalThis, "SpeechSynthesisUtterance", { configurable: true, value: undefined });
    try {
      expect(speakBrowserFallback("teste")).toBe(false);
    } finally {
      Object.defineProperty(globalThis, "speechSynthesis", { configurable: true, value: originalSynthesis });
      Object.defineProperty(globalThis, "SpeechSynthesisUtterance", { configurable: true, value: originalUtterance });
    }
  });
});

describe("voice command parsing", () => {
  it("accepts stop commands independent of accents and case", () => {
    expect(isVoiceStop("PÁRE!")).toBe(true);
    expect(isVoiceStop(" cancelar ")).toBe(true);
    expect(isVoiceStop("pare agora")).toBe(false);
  });

  it("extracts a command after the wake word", () => {
    expect(extractWakeCommand("Bauer, abra o projeto")).toBe("abra o projeto");
    expect(extractWakeCommand("pode BAUER: mostrar status")).toBe("mostrar status");
    expect(extractWakeCommand("bauerman mostrar status")).toBeNull();
    expect(extractWakeCommand("mostrar status")).toBeNull();
  });
});

describe("automatic recording stop", () => {
  it("stops after speech followed by silence", () => {
    expect(shouldStopRecording({
      heardSpeech: true,
      silentForMs: VOICE_SILENCE_MS,
      noSpeechForMs: 4000,
    })).toBe(true);
  });

  it("keeps recording while speech continues", () => {
    expect(shouldStopRecording({
      heardSpeech: true,
      silentForMs: VOICE_SILENCE_MS - 1,
      noSpeechForMs: 4000,
    })).toBe(false);
  });

  it("stops an empty recording after the no-speech timeout", () => {
    expect(shouldStopRecording({
      heardSpeech: false,
      silentForMs: 0,
      noSpeechForMs: VOICE_NO_SPEECH_TIMEOUT_MS,
    })).toBe(true);
  });

  it("enforces the maximum recording duration", () => {
    expect(shouldStopRecording({
      heardSpeech: true,
      silentForMs: 10,
      noSpeechForMs: VOICE_MAX_RECORDING_MS,
    })).toBe(true);
  });
});

describe("long spoken answers", () => {
  const longText = Array.from({ length: 90 }, (_, i) => `- Item ${i} do resumo do projeto, com detalhes.`).join("\n");

  function fakePlayer(synthesize: (text: string) => Promise<Blob>) {
    const finish: Array<() => void> = [];
    const stopped: number[] = [];
    const player = new SpeechPlayer(synthesize, () => {
      const index = finish.length;
      let end: () => void = () => {};
      const ended = new Promise<void>((resolve) => { end = resolve; });
      finish.push(end);
      return { started: Promise.resolve(), ended, stop: () => { stopped.push(index); end(); } } as SpeechPlayback;
    });
    return { player, finish, stopped };
  }
  const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

  it("splits without losing text and keeps every part under the server limit", () => {
    for (const text of [longText, "a".repeat(5000), "palavra ".repeat(900), "Curta."]) {
      const parts = splitSpeechText(text);
      expect(parts[0].length).toBeLessThanOrEqual(SPEECH_FIRST_PART_CHARS);
      expect(parts.every((part) => part.length <= SPEECH_PART_CHARS)).toBe(true);
      expect(parts.join("").replace(/\s/g, "")).toBe(text.replace(/\s/g, ""));
    }
  });

  it("skips parts that have nothing to say", () => {
    expect(splitSpeechText("---")).toEqual([]);
    expect(splitSpeechText("   ")).toEqual([]);
  });

  it("speaks every part in order, fetching only one ahead", async () => {
    const asked: string[] = [];
    const { player, finish } = fakePlayer(async (text) => { asked.push(text); return new Blob(); });
    const parts = splitSpeechText(longText);
    expect(longText.length).toBeGreaterThan(4096);
    await player.speak(longText, () => { throw new Error("não deveria cortar"); });
    for (let i = 0; i < parts.length; i += 1) {
      await settle();
      expect(finish.length).toBe(i + 1);
      expect(asked.length).toBe(Math.min(i + 2, parts.length));
      finish[i]();
    }
    await settle();
    expect(asked).toEqual(parts);
  });

  it("stops for good when interrupted", async () => {
    const { player, finish, stopped } = fakePlayer(async () => new Blob());
    await player.speak(longText, () => {});
    player.stop();
    await settle();
    expect(stopped).toEqual([0]);
    expect(finish.length).toBe(1);
  });

  it("retries a later part once, then reports the cut without rejecting", async () => {
    let calls = 0;
    const { player, finish } = fakePlayer(async () => {
      calls += 1;
      if (calls > 1) throw new Error("503");
      return new Blob();
    });
    const onCut = vi.fn();
    await player.speak(longText, onCut);
    finish[0]();
    await settle();
    expect(calls).toBe(3);
    expect(onCut).toHaveBeenCalledOnce();
  });

  it("rejects when nothing could be spoken, so the browser voice can take over", async () => {
    const { player } = fakePlayer(async () => { throw new Error("503"); });
    await expect(player.speak("Oi", () => {})).rejects.toThrow("503");
  });
});
