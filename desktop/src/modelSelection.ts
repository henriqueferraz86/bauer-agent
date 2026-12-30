import { api } from "./api/client";

export const MODEL_SELECTION_EVENT = "bauer:model-selection";
export interface ModelSelection { model: string; provider: string; auto?: boolean }
let revision = 0;

function publish(selection: ModelSelection): void {
  window.dispatchEvent(new CustomEvent(MODEL_SELECTION_EVENT, { detail: selection }));
}

export async function refreshModelSelection(): Promise<ModelSelection | null> {
  const startedAt = revision;
  const status = await api.get<ModelSelection>("/status");
  // A slow status request started before a switch cannot undo the new HUD.
  if (startedAt !== revision) return null;
  const selection = { model: status.model, provider: status.provider || "", auto: Boolean(status.auto) };
  publish(selection);
  return selection;
}

export function switchModel(model: string, provider?: string): Promise<ModelSelection> {
  return requestSwitch({ model, ...(provider ? { provider } : {}) });
}

/** Volta à troca por complexidade: cada pedido escolhe o modelo do seu nível. */
export function selectAutomatic(): Promise<ModelSelection> {
  return requestSwitch({ auto: true });
}

async function requestSwitch(body: Record<string, unknown>): Promise<ModelSelection> {
  revision += 1;
  const response = await api.post<{ active: string; provider: string; auto?: boolean }>("/models/switch", body);
  revision += 1;
  const selection = { model: response.active, provider: response.provider || "", auto: Boolean(response.auto) };
  publish(selection);
  return selection;
}
