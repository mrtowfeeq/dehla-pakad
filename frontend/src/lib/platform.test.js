import { OPEN, blockMessage, clockSkew, formatRemaining, isMaintenance, remaining } from "./platform";

test("only a closed platform blocks, with the server's reason", () => {
  expect(blockMessage(OPEN)).toBeNull();
  expect(blockMessage(null)).toBeNull();
  expect(blockMessage({ matchmaking_open: false, message: "New matches are paused for maintenance: Upgrade." }))
    .toBe("New matches are paused for maintenance: Upgrade.");
  expect(blockMessage({ matchmaking_open: false })).toBe("New matches are unavailable right now.");
});

test("maintenance is scheduled or active", () => {
  expect(isMaintenance({ maintenance: { state: "scheduled" } })).toBe(true);
  expect(isMaintenance({ maintenance: { state: "active" } })).toBe(true);
  expect(isMaintenance({ maintenance: { state: "operational" } })).toBe(false);
});

test("the countdown uses the server's clock", () => {
  const now = Date.parse("2026-12-03T12:00:00Z");
  const skew = clockSkew({ server_time: "2026-12-03T12:00:30Z" }, now);
  expect(skew).toBe(30000);
  expect(remaining("2026-12-03T12:05:00Z", skew, now)).toBe(270000);
  expect(remaining("2026-12-03T11:00:00Z", skew, now)).toBe(0);
  expect(remaining(null, skew, now)).toBeNull();
  expect(clockSkew({}, now)).toBe(0);
});

test("remaining time reads naturally", () => {
  expect(formatRemaining(270000)).toBe("4:30");
  expect(formatRemaining(9000)).toBe("0:09");
  expect(formatRemaining(2 * 3600000 + 5 * 60000)).toBe("2h 05m");
  expect(formatRemaining(null)).toBe("");
});
