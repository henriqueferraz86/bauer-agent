import { describe, expect, it, vi } from "vitest";
import { openClaudeLogin, validateClaudeLoginUrl } from "./claudeCode";

const URL_OK = "https://claude.ai/oauth/authorize?x=1";

describe("login do Claude Code", () => {
  it("aceita somente endereços da Anthropic em HTTPS", () => {
    expect(validateClaudeLoginUrl(URL_OK)).toBe(URL_OK);
    for (const bad of ["http://claude.ai/oauth", "https://claude.ai.evil.example/oauth"]) {
      expect(() => validateClaudeLoginUrl(bad)).toThrow("inválido");
    }
  });

  it("abre a janela antes de esperar o servidor", async () => {
    const calls: string[] = [];
    const popup = { location: { href: "" } };
    await openClaudeLogin(
      async () => { calls.push("start"); return { authorization_url: URL_OK }; },
      () => { calls.push("popup"); return popup; },
    );
    expect(calls).toEqual(["popup", "start"]);
    expect(popup.location.href).toBe(URL_OK);
  });

  it("devolve o link mesmo com a janela bloqueada", async () => {
    expect(await openClaudeLogin(async () => ({ authorization_url: URL_OK }), () => null)).toBe(URL_OK);
  });

  it("fecha a janela quando o servidor falha", async () => {
    const close = vi.fn();
    await expect(openClaudeLogin(
      async () => { throw new Error("409"); }, () => ({ location: { href: "" }, close }),
    )).rejects.toThrow("409");
    expect(close).toHaveBeenCalledOnce();
  });
});
