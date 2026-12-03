// Platform status (v1.2.0): administrative maintenance and the short restart drain, from
// GET /api/platform/status and the "platform_state" WebSocket message. The server decides; this only
// explains why new matches are unavailable and counts down to a scheduled start.

export const OPEN = { maintenance: { state: "operational" }, draining: false, matchmaking_open: true, message: null };

/** Why new matches cannot begin now (shown next to the disabled button), or null. */
export function blockMessage(status) {
  if (!status || status.matchmaking_open !== false) return null;
  return status.message || "New matches are unavailable right now.";
}

export function isMaintenance(status) {
  const state = status?.maintenance?.state;
  return state === "active" || state === "scheduled";
}

/** Server time minus this device's time, in ms, from a status' server_time (0 if unknown). */
export function clockSkew(status, now = Date.now()) {
  const server = Date.parse(status?.server_time || "");
  return Number.isFinite(server) ? server - now : 0;
}

/** Milliseconds until ``iso`` on the server's clock, or null. */
export function remaining(iso, skew = 0, now = Date.now()) {
  const target = Date.parse(iso || "");
  if (!Number.isFinite(target)) return null;
  return Math.max(0, target - (now + skew));
}

/** "2h 05m", "4:07" or "0:09". */
export function formatRemaining(ms) {
  if (ms === null || ms === undefined) return "";
  const total = Math.ceil(ms / 1000);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  if (hours > 0) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}
