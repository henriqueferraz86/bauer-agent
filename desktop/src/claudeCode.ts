export interface ClaudeCodeStatus {
  installed: boolean;
  connected: boolean;
  status: "disconnected" | "pending" | "connected" | "error";
  plan?: string;
  login_expires_at?: string | number | null;
  error?: string;
}

const LOGIN_HOSTS = ["claude.ai", "claude.com", "platform.claude.com"];

export function validateClaudeLoginUrl(raw: string): string {
  const url = new URL(raw);
  if (url.protocol !== "https:" || !LOGIN_HOSTS.includes(url.hostname)) {
    throw new Error("Link de login do Claude inválido.");
  }
  return url.toString();
}

interface LoginPopup {
  location: { href: string };
  close?: () => void;
}

export async function openClaudeLogin(
  start: () => Promise<{ authorization_url: string }>,
  openPopup: () => LoginPopup | null,
): Promise<string> {
  // Abre dentro do clique; depois do await o navegador bloquearia o popup.
  const popup = openPopup();
  try {
    const url = validateClaudeLoginUrl((await start()).authorization_url);
    if (popup) popup.location.href = url;
    return url;
  } catch (error) {
    popup?.close?.();
    throw error;
  }
}
