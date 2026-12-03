import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { ConfirmDialog } from "@/components/admin/ConfirmDialog";
import { CancelMatchDialog } from "@/pages/AdminLiveMatches";
import { useVerifiedRequest } from "@/hooks/useVerifiedRequest";

// Clerk's handler, as in @clerk/shared createReverificationHandler: on a hint it opens its own modal and,
// only after a successful verification, calls the fetcher exactly once more with the same arguments.
jest.mock("@clerk/react", () => ({
  useReverification: (fetcher) => async (...args) => {
    let result = await fetcher(undefined, ...args);
    if (result?.clerk_error) {
      const outcome = await global.__openClerkModal();
      result = await fetcher(outcome, ...args);
    }
    return result;
  },
}));
jest.mock("sonner", () => ({ toast: { success: jest.fn(), error: jest.fn() } }));
jest.mock("react-router-dom", () => ({ Link: ({ to, children }) => <a href={to}>{children}</a> }));
jest.mock("@/lib/api", () => ({ errMsg: (e) => e?.message || "error" }));
jest.mock("@/context/AppContext", () => ({ useApp: () => ({ api: global.__api }) }));

global.IS_REACT_ACT_ENVIRONMENT = true;

const HINT = { response: { status: 403, data: { clerk_error: { type: "forbidden", reason: "reverification-error",
  metadata: { reverification: { level: "first_factor", afterMinutes: 10 } } } } } };
const MATCH = { game_id: "g1", room_code: "ROOM01", stake: { entry: 100, name: "Chai" },
  players: [{ user_id: "a" }, { user_id: "b" }, { user_id: "c" }, { user_id: "d" }] };

let root;
let container;
let seen;
const tid = (id) => document.querySelector(`[data-testid="${id}"]`);
const tick = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 40)); });

function type(input, value) {
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value").set;
  act(() => { setter.call(input, value); input.dispatchEvent(new Event("input", { bubbles: true })); });
}

/** What Clerk does: a modal rendered straight into <body>, outside our dialog. Records whether it is usable. */
function clerkModal(outcome) {
  return () => {
    const modal = document.createElement("div");
    modal.innerHTML = '<input data-testid="clerk-password"><button data-testid="clerk-continue">Continue</button>';
    document.body.appendChild(modal);
    const input = modal.querySelector("input");
    input.focus();
    seen = {
      ourDialogOpen: Boolean(document.querySelector('[role="dialog"][data-state="open"]')),
      bodyPointerEvents: document.body.style.pointerEvents,
      clerkHidden: Boolean(modal.closest("[aria-hidden='true']")),
      focusStays: document.activeElement === input,
    };
    modal.remove();
    return outcome === "verified" ? Promise.resolve({ verified: true })
      : Promise.reject(Object.assign(new Error("User cancelled attempted verification"), { code: "reverification_cancelled" }));
  };
}

beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  seen = null;
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  delete global.__openClerkModal;
});

test("the root cause: an open modal dialog makes a modal opened outside it unusable", async () => {
  act(() => { root.render(<Dialog open onOpenChange={() => {}}><DialogContent aria-describedby={undefined}><DialogTitle>Ours</DialogTitle>
    <input data-testid="ours" /></DialogContent></Dialog>); });
  await tick();
  const outside = document.createElement("input");
  document.body.appendChild(outside);
  outside.focus();
  expect(document.body.style.pointerEvents).toBe("none"); // no click reaches anything outside our dialog
  expect(document.activeElement).not.toBe(outside); // focus is pulled back into our dialog
  outside.remove();
});

test("cancelling a match: our dialog steps aside for Clerk, then the same request is sent once more", async () => {
  global.__openClerkModal = clerkModal("verified");
  global.__api = { request: jest.fn().mockRejectedValueOnce(HINT).mockResolvedValueOnce({ data: { result: "cancelled" } }) };
  const cancelled = jest.fn();
  act(() => { root.render(<CancelMatchDialog match={MATCH} onClose={() => {}} onCancelled={cancelled} />); });
  await tick();
  type(tid("cancel-match-reason"), "Server issue affecting this table");
  type(tid("cancel-match-code"), "room01");
  await act(async () => { tid("cancel-match-submit").click(); });
  await tick();
  expect(seen).toEqual({ ourDialogOpen: false, bodyPointerEvents: "", clerkHidden: false, focusStays: true });
  const sent = global.__api.request.mock.calls.map(([config]) => config);
  expect(sent).toHaveLength(2);
  expect(sent[1]).toEqual({ ...sent[0], freshToken: true });
  expect(sent[0]).toMatchObject({ method: "post", url: "/admin/matches/g1/cancel", freshToken: false,
    data: { reason: "Server issue affecting this table", confirm_code: "ROOM01" } });
  expect(cancelled).toHaveBeenCalledTimes(1);
});

test("dismissing Clerk's dialog cancels nothing and brings our dialog back with what was typed", async () => {
  global.__openClerkModal = clerkModal("cancelled");
  global.__api = { request: jest.fn().mockRejectedValueOnce(HINT) };
  const cancelled = jest.fn();
  act(() => { root.render(<CancelMatchDialog match={MATCH} onClose={() => {}} onCancelled={cancelled} />); });
  await tick();
  type(tid("cancel-match-reason"), "Server issue affecting this table");
  type(tid("cancel-match-code"), "ROOM01");
  await act(async () => { tid("cancel-match-submit").click(); });
  await tick();
  expect(seen.ourDialogOpen).toBe(false);
  expect(seen.focusStays).toBe(true);
  expect(global.__api.request).toHaveBeenCalledTimes(1); // never retried
  expect(cancelled).not.toHaveBeenCalled();
  expect(tid("cancel-match-dialog")).not.toBeNull();
  expect(tid("cancel-match-reason").value).toBe("Server issue affecting this table");
  expect(tid("cancel-match-code").value).toBe("ROOM01");
  expect(tid("cancel-match-submit").disabled).toBe(false);
  expect(document.body.style.pointerEvents).toBe("none"); // our dialog is modal again
});

function RoleChange({ onDone }) {
  const request = useVerifiedRequest(global.__api);
  return (
    <ConfirmDialog open onOpenChange={() => {}} title="Change role" requireReason confirmLabel="Change role"
      onConfirm={async (reason) => {
        try {
          await request({ method: "patch", url: "/users/u9/role", data: { role: "moderator", reason } });
          onDone("changed");
        } catch (failure) {
          onDone(failure.code || "error");
        }
      }} />
  );
}

test.each([["verified", "changed", 2], ["cancelled", "reverification_cancelled", 1]])(
  "the shared confirmation dialog (staff roles) steps aside for Clerk too: %s",
  async (outcome, result, requests) => {
    global.__openClerkModal = clerkModal(outcome);
    global.__api = { request: jest.fn().mockRejectedValueOnce(HINT).mockResolvedValueOnce({ data: { ok: true } }) };
    const done = jest.fn();
    act(() => { root.render(<RoleChange onDone={done} />); });
    await tick();
    type(tid("admin-confirm-reason"), "Promoted to moderator");
    await act(async () => { tid("admin-confirm-submit").click(); });
    await tick();
    expect(seen).toEqual({ ourDialogOpen: false, bodyPointerEvents: "", clerkHidden: false, focusStays: true });
    expect(done).toHaveBeenCalledWith(result);
    expect(global.__api.request).toHaveBeenCalledTimes(requests);
    expect(tid("admin-confirm-reason").value).toBe("Promoted to moderator"); // kept for a second try
  });
