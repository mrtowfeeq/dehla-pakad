import { createContext, useContext, useEffect, useState } from "react";
import { useApp, useSocketEvent } from "@/context/AppContext";
import { OPEN, clockSkew } from "@/lib/platform";

const Ctx = createContext({ status: OPEN, skew: 0 });

// Re-read now and then in case a WebSocket message was missed (for example while reconnecting).
const REFRESH_MS = 60000;

export function PlatformProvider({ children }) {
  const { api, connected } = useApp();
  const [value, setValue] = useState({ status: OPEN, skew: 0 });

  const accept = (status) => {
    if (status && typeof status === "object" && status.maintenance) setValue({ status, skew: clockSkew(status) });
  };

  useEffect(() => {
    let alive = true;
    const load = () => api.get("/platform/status").then((r) => { if (alive) accept(r.data); }).catch(() => {});
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => { alive = false; clearInterval(timer); };
  }, [api, connected]);

  useSocketEvent((m) => {
    if (m.type === "platform_state") accept(m);
  });

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export const usePlatform = () => useContext(Ctx);
