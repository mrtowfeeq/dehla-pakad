import { useMemo } from "react";
import axios from "axios";
import { useAuth } from "@clerk/react";
import { isSessionReplacedError, notifySessionReplaced } from "@/lib/sessionReplaced";

// The backend's public address. In production the site and its /api are served from the same domain by
// Nginx, so when REACT_APP_BACKEND_URL is not set the page's own origin is used (never a crash).
export function resolveBackendUrl(configured, origin) {
  const value = String(configured || "").trim().replace(/\/+$/, "");
  return value || String(origin || "").replace(/\/+$/, "");
}
export const BACKEND_URL = resolveBackendUrl(process.env.REACT_APP_BACKEND_URL,
  typeof window !== "undefined" ? window.location.origin : "");
export const API = `${BACKEND_URL}/api`;
export const WS_URL = `${BACKEND_URL.replace(/^http/, "ws")}/api/ws`;

export function useApi() {
  const { getToken } = useAuth();
  return useMemo(() => {
    const inst = axios.create({ baseURL: API });
    inst.interceptors.request.use(async (cfg) => {
      // freshToken: set after Clerk's "confirm it's you" step, so the new sign-in age reaches the server.
      const t = await getToken(cfg.freshToken ? { skipCache: true } : undefined);
      if (t) cfg.headers.Authorization = `Bearer ${t}`;
      return cfg;
    });
    inst.interceptors.response.use(undefined, (error) => {
      if (isSessionReplacedError(error)) notifySessionReplaced(error.response.data.detail.message);
      return Promise.reject(error);
    });
    return inst;
  }, [getToken]);
}

export const errMsg = (e) => {
  const detail = e?.response?.data?.detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail) && typeof detail.message === "string") return detail.message;
  return detail?.toString?.() || e?.message || "Something went wrong";
};

export const SUIT_SYMBOL = { S: "♠", H: "♥", D: "♦", C: "♣" };
export const SUIT_NAME = { S: "Spades", H: "Hearts", D: "Diamonds", C: "Clubs" };
export const isRed = (s) => s === "H" || s === "D";
export const cardSuit = (c) => c.slice(-1);
export const cardRank = (c) => c.slice(0, -1);
export const TEAM_NAME = ["Team A", "Team B"];
export const VICTORY_LABEL = { normal: "Normal Win", koth: "Koth", grand_slam: "Grand Slam · 13 Mann" };
export const REASON_LABEL = {
  three_tens: "Captured three tens", koth_declined: "Koth declined — three tens", koth_fourth_ten: "Captured the fourth ten",
  automatic_koth: "Automatic Koth — 3rd & 4th ten in one trick", grand_slam: "Won all 13 tricks",
  grand_slam_failed: "Grand Slam attempt failed", equal_tens: "Tens split 2–2, won 7 tricks",
  two_tens_seven_tricks: "Two tens and 7 tricks, opponents hold a ten",
};
