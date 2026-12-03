import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { useVerifiedRequest } from "./useVerifiedRequest";

// Minimal stand-in for Clerk's hook: on a reverification hint it "confirms" and calls the fetcher again.
jest.mock("@clerk/react", () => ({
  // Like Clerk, every argument is passed on to the fetcher.
  useReverification: (fetcher) => async (...args) => {
    const first = await fetcher(undefined, ...args);
    if (first?.clerk_error && global.__confirm) return fetcher({ verified: true }, ...args);
    return first;
  },
}));

global.IS_REACT_ACT_ENVIRONMENT = true;

const hint = { response: { status: 403, data: { clerk_error: { reason: "reverification-error" } } } };

function hookFor(api) {
  let request;
  function Probe() {
    request = useVerifiedRequest(api);
    return null;
  }
  const container = document.createElement("div");
  const root = createRoot(container);
  act(() => root.render(React.createElement(Probe)));
  return { request: (config) => request(config), unmount: () => act(() => root.unmount()) };
}

afterEach(() => { delete global.__confirm; });

test("a reverification answer is retried once with a fresh token", async () => {
  global.__confirm = true;
  const api = { request: jest.fn().mockRejectedValueOnce(hint).mockResolvedValueOnce({ data: { ok: true } }) };
  const hook = hookFor(api);
  await expect(hook.request({ method: "patch", url: "/users/u/role" })).resolves.toEqual({ ok: true });
  expect(api.request.mock.calls[0][0].freshToken).toBe(false);
  expect(api.request.mock.calls[1][0].freshToken).toBe(true);
  hook.unmount();
});

test("a hint that survives confirmation is an error, and other errors pass through", async () => {
  global.__confirm = true;
  const hook = hookFor({ request: jest.fn().mockRejectedValue(hint) });
  await expect(hook.request({ url: "/x" })).rejects.toThrow("could not be confirmed");
  hook.unmount();

  const denied = { response: { status: 403, data: { detail: "Not allowed" } } };
  const other = hookFor({ request: jest.fn().mockRejectedValue(denied) });
  await expect(other.request({ url: "/x" })).rejects.toBe(denied);
  other.unmount();
});
