import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { BlockedHint, MaintenanceBanner } from "./MaintenanceBanner";

jest.mock("@/context/PlatformContext", () => ({ usePlatform: () => global.__platform }));

global.IS_REACT_ACT_ENVIRONMENT = true;

let root;
let container;
const tid = (id) => container.querySelector(`[data-testid="${id}"]`);

beforeEach(() => {
  jest.useFakeTimers().setSystemTime(new Date("2026-12-03T12:00:00Z"));
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  jest.useRealTimers();
});

function render(maintenance) {
  global.__platform = { status: { maintenance, matchmaking_open: maintenance.state !== "active" }, skew: 0 };
  act(() => { root.render(<MaintenanceBanner />); });
}

test("nothing is shown while the platform is operational", () => {
  render({ state: "operational" });
  expect(tid("maintenance-banner")).toBeNull();
});

test("a scheduled window counts down to its start and says running matches continue", () => {
  render({ state: "scheduled", reason: "Database upgrade", starts_at: "2026-12-03T12:04:30Z" });
  expect(tid("maintenance-countdown").textContent).toBe("4:30");
  expect(tid("maintenance-banner-text").textContent).toContain("Database upgrade");
  expect(tid("maintenance-banner-text").textContent).toContain("matches in progress continue");
  act(() => { jest.advanceTimersByTime(30000); });
  expect(tid("maintenance-countdown").textContent).toBe("4:00");
});

test("active maintenance gives the reason, never a restart, and the expected end", () => {
  render({ state: "active", reason: "Database upgrade", expected_end: "2026-12-03T13:00:00Z" });
  const text = tid("maintenance-banner-text").textContent;
  expect(text).toContain("paused for maintenance: Database upgrade");
  expect(text).not.toMatch(/restart/i);
  expect(tid("maintenance-countdown").textContent).toBe("1h 00m");
});

test("the hint under a disabled button shows the server's reason", () => {
  act(() => { root.render(<BlockedHint message="New matches are paused for maintenance: Upgrade." />); });
  expect(tid("new-match-blocked").textContent).toContain("Upgrade");
  act(() => { root.render(<BlockedHint message={null} />); });
  expect(tid("new-match-blocked")).toBeNull();
});
