import { useEffect, useState } from "react";
import type { ChatActivityState } from "../chatActivity";
import { liveStatus } from "../chatRecovery";

export default function ChatLiveStatus({ state, busy }: { state: ChatActivityState; busy: boolean }) {
  const [waited, setWaited] = useState(0);
  useEffect(() => {
    const received = Date.now();
    setWaited(0);
    const timer = window.setInterval(() => setWaited(Math.floor((Date.now() - received) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, [state.snapshot]);
  const status = liveStatus(state, busy, waited);
  if (!status) return null;
  const icon = status.tone === "ok" ? "ti-loader-2 spin" : status.tone === "wait" ? "ti-hourglass" : "ti-alert-triangle";
  return (
    <div className={`chat-live-status ${status.tone}`} role={status.tone === "ok" ? undefined : "status"}>
      <i className={`ti ${icon}`} aria-hidden="true" /><span>{status.text}</span>
    </div>
  );
}
