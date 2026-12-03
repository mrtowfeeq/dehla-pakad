import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { PausedOverlay } from "./PausedOverlay";

global.IS_REACT_ACT_ENVIRONMENT = true;
let root;
let container;
const tid = (id) => container.querySelector(`[data-testid="${id}"]`);

beforeEach(() => {
  jest.useFakeTimers();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  jest.useRealTimers();
});

test("nothing is shown while the match is not paused", () => {
  act(() => { root.render(<PausedOverlay paused={null} />); });
  expect(tid("paused-overlay")).toBeNull();
});

test("a pause shows the reason and who paused, never a name", () => {
  act(() => { root.render(<PausedOverlay paused={{ source: "administrator", sources: ["admin"], reason: "Checking a report",
    resuming: false, remaining_seconds: 12.4 }} />); });
  expect(tid("paused-source").textContent).toBe("Paused by an administrator");
  expect(tid("paused-reason").textContent).toBe("Checking a report");
  expect(tid("paused-remaining").textContent).toContain("13 s left");
  act(() => { root.render(<PausedOverlay paused={{ source: "maintenance", sources: ["maintenance"], reason: "Upgrade" }} />); });
  expect(tid("paused-source").textContent).toBe("Paused for maintenance");
});

test("the resume countdown follows the server time, with the table's clock offset", () => {
  const serverNow = Date.now() + 60_000;  // this device is a minute behind the server
  const resumeAt = new Date(serverNow + 3000).toISOString();
  act(() => { root.render(<PausedOverlay paused={{ resuming: true, resume_at: resumeAt, sources: [] }} serverOffsetMs={60_000} />); });
  expect(tid("paused-countdown").textContent).toBe("3");
  act(() => { jest.advanceTimersByTime(1100); });
  expect(tid("paused-countdown").textContent).toBe("2");
  act(() => { jest.advanceTimersByTime(2500); });
  expect(tid("paused-countdown").textContent).toBe("0");
});

test("after a restart the table says it is held while the server starts up", () => {
  act(() => { root.render(<PausedOverlay paused={{ source: "server", sources: [], reason: null, resuming: false,
    message: "The server restarted. Play continues as soon as it has finished starting up.", remaining_seconds: 9 }} />); });
  expect(tid("paused-source").textContent).toBe("Held while the server starts up");
  expect(tid("paused-message").textContent).toContain("server restarted");
  expect(tid("paused-remaining").textContent).toContain("9 s left");
});
