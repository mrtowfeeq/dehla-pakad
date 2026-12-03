import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { CancelMatchDialog, PauseMatchDialog, REFUND_LABEL, pauseLabel } from "./AdminLiveMatches";
import { maintenancePhase, pauseProgressText } from "./AdminMaintenance";

jest.mock("react-router-dom", () => ({ Link: ({ to, children }) => <a href={to}>{children}</a> }));
jest.mock("sonner", () => ({ toast: { success: jest.fn(), error: jest.fn(), warning: jest.fn() } }));
jest.mock("@/context/AppContext", () => ({ useApp: () => ({ api: {} }) }));
jest.mock("@/lib/api", () => ({ errMsg: (e) => e?.message || "error" }));
jest.mock("@/hooks/useVerifiedRequest", () => ({ useVerifiedRequest: () => global.__verified }));
jest.mock("@/components/ui/dialog", () => {
  const Pass = ({ children, ...props }) => <div data-testid={props["data-testid"]}>{children}</div>;
  return { Dialog: ({ children }) => <div>{children}</div>, DialogContent: Pass, DialogDescription: Pass,
    DialogFooter: Pass, DialogHeader: Pass, DialogTitle: Pass };
});

global.IS_REACT_ACT_ENVIRONMENT = true;

let root;
let container;
const tid = (id) => container.querySelector(`[data-testid="${id}"]`);
const MATCH = { game_id: "g1", room_code: "ROOM01", stake: { entry: 100, name: "Chai" },
  players: [{ user_id: "a" }, { user_id: "b" }, { user_id: "c" }, { user_id: "d", is_bot: false }] };

function type(input, value) {
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value").set;
  act(() => { setter.call(input, value); input.dispatchEvent(new Event("input", { bubbles: true })); });
}

beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  global.__verified = jest.fn().mockResolvedValue({ result: "cancelled", cancellation: { refund_status: "pending" } });
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

test("cancelling needs a reason of ten characters and the exact room code, then sends one request", async () => {
  const done = jest.fn();
  act(() => { root.render(<CancelMatchDialog match={MATCH} onClose={() => {}} onCancelled={done} />); });
  const submit = tid("cancel-match-submit");
  expect(submit.disabled).toBe(true);
  type(tid("cancel-match-reason"), "too short");
  type(tid("cancel-match-code"), "room01");
  expect(submit.disabled).toBe(true);
  type(tid("cancel-match-reason"), "Server issue affecting this table");
  type(tid("cancel-match-code"), "ROOM02");
  expect(submit.disabled).toBe(true);
  type(tid("cancel-match-code"), "room01");
  expect(submit.disabled).toBe(false);
  await act(async () => { submit.click(); });
  expect(global.__verified).toHaveBeenCalledTimes(1);
  expect(global.__verified).toHaveBeenCalledWith({ method: "post", url: "/admin/matches/g1/cancel",
    data: { reason: "Server issue affecting this table", confirm_code: "ROOM01" } });
  expect(done).toHaveBeenCalled();
  expect(container.textContent).toContain("entry back once it is confirmed");
});

test("refund labels never claim a refund before it is verified", () => {
  expect(REFUND_LABEL.pending).toBe("Refund pending");
  expect(REFUND_LABEL.refunded).toBe("Refunded (verified)");
  expect(REFUND_LABEL.under_review).toBe("Under review");
});

test("the maintenance phase follows the stored state and what is still running", () => {
  expect(maintenancePhase({ maintenance: { effective: "operational" } })).toBe("Operational");
  expect(maintenancePhase({ maintenance: { effective: "scheduled" } })).toBe("Scheduled");
  expect(maintenancePhase({ maintenance: { effective: "active" }, readiness: { ready_for_deployment: false } })).toBe("Draining");
  expect(maintenancePhase({ maintenance: { effective: "active" }, readiness: { ready_for_deployment: true } })).toBe("Ready");
});

// ---------------- Phase 2B: pause and resume ----------------

test("pausing needs a reason and the exact room code, then sends one verified request", async () => {
  global.__verified = jest.fn().mockResolvedValue({ result: "paused" });
  const done = jest.fn();
  act(() => { root.render(<PauseMatchDialog match={MATCH} onClose={() => {}} onDone={done} />); });
  const submit = tid("pause-match-submit");
  type(tid("pause-match-reason"), "short");
  type(tid("pause-match-code"), "ROOM01");
  expect(submit.disabled).toBe(true);
  type(tid("pause-match-reason"), "Checking a reported problem");
  expect(submit.disabled).toBe(false);
  await act(async () => { submit.click(); });
  expect(global.__verified).toHaveBeenCalledTimes(1);
  expect(global.__verified).toHaveBeenCalledWith({ method: "post", url: "/admin/matches/g1/pause",
    data: { reason: "Checking a reported problem", confirm_code: "ROOM01" } });
  expect(done).toHaveBeenCalled();
  expect(container.textContent).toContain("They cannot exit while it is paused");
});

test("resuming uses its own endpoint and explains the countdown", async () => {
  global.__verified = jest.fn().mockResolvedValue({ result: "resuming" });
  act(() => { root.render(<PauseMatchDialog match={MATCH} resume onClose={() => {}} onDone={() => {}} />); });
  expect(container.textContent).toContain("3-second countdown");
  type(tid("pause-match-reason"), "Problem checked and fixed");
  type(tid("pause-match-code"), "room01");
  await act(async () => { tid("pause-match-submit").click(); });
  expect(global.__verified.mock.calls[0][0].url).toBe("/admin/matches/g1/resume");
});

test("the row badge names who holds the pause", () => {
  expect(pauseLabel(null)).toBeNull();
  expect(pauseLabel({ sources: ["admin"] })).toBe("Paused · administrator");
  expect(pauseLabel({ sources: ["maintenance"] })).toBe("Paused · maintenance");
  expect(pauseLabel({ sources: ["admin", "maintenance"] })).toBe("Paused · administrator + maintenance");
  expect(pauseLabel({ sources: [], resuming: true })).toBe("Resuming");
  // never shown as a completed pause before it is saved
  expect(pauseLabel({ sources: ["admin"] }, "pending")).toBe("Pause pending · not saved yet (retrying)");
  expect(pauseLabel(null, "requested")).toBe("Pause requested · not applied yet (retrying)");
  expect(pauseLabel({ sources: [], recovering: true }, "recovering")).toBe("Held · server starting up");
  expect(pauseLabel({ sources: ["admin"] }, "confirmed")).toBe("Paused · administrator");
});

test("maintenance never reports every match paused until the server confirms all of them", () => {
  const pending = { desired: "pause", eligible: 3, paused: ["a"], pending: ["b"], failed: ["c"], complete: false };
  expect(pauseProgressText(pending)).toBe("Pausing: 1 of 3 confirmed paused · 1 pending · 1 failed (retried automatically)");
  expect(pauseProgressText({ ...pending, paused: ["a", "b", "c"], pending: [], failed: [], complete: true }))
    .toBe("All 3 running matches are paused");
  expect(pauseProgressText({ desired: "drain", held: ["a"], failed: [] })).toBe("Resuming: 1 match still held by maintenance");
  expect(pauseProgressText({ desired: "drain", held: [], failed: [] })).toBeNull();
  expect(maintenancePhase({ maintenance: { effective: "active", mode: "pause" }, pause_progress: { complete: false } })).toBe("Pausing matches");
  expect(maintenancePhase({ maintenance: { effective: "active", mode: "pause" }, pause_progress: { complete: true } })).toBe("Matches paused");
});

test("a pause that is not saved yet is reported as pending, never as done", async () => {
  const { toast } = jest.requireMock("sonner");
  toast.success.mockClear();
  global.__verified = jest.fn().mockResolvedValue({ result: "pending" });
  act(() => { root.render(<PauseMatchDialog match={MATCH} onClose={() => {}} onDone={() => {}} />); });
  type(tid("pause-match-reason"), "Checking a reported problem");
  type(tid("pause-match-code"), "ROOM01");
  await act(async () => { tid("pause-match-submit").click(); });
  expect(toast.success).not.toHaveBeenCalled();
  expect(toast.warning.mock.calls[0][0]).toMatch(/^Pause pending: .*not saved yet/);
});

test("the maintenance page says when matches are held while the server starts up", () => {
  expect(pauseProgressText({ desired: "drain", held: [], failed: [], recovering: ["a", "b"] }))
    .toBe("Starting up: 2 matches are held until the maintenance state is applied");
});
