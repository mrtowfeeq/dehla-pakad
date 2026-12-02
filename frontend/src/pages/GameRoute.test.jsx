import React, { act } from "react";
import { createRoot } from "react-dom/client";
import GameRoute from "./GameRoute";

jest.mock("react-router-dom", () => ({ useParams: () => ({ gameId: global.__gameId }) }));
jest.mock("@/context/AppContext", () => ({ useApp: () => global.__app }));
jest.mock("@/pages/GameTable", () => () => <div data-testid="dehla-table" />);
jest.mock("@/pages/BiddingTable", () => () => <div data-testid="bidding-table" />);

global.IS_REACT_ACT_ENVIRONMENT = true;
let root;
let container;
beforeEach(() => {
  window.sessionStorage.clear();
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(() => act(() => root.unmount()));

test.each([
  [{ game_type: "bidding" }, "bidding-table"],
  [{ game_type: "dehla_pakad" }, "dehla-table"],
  [{}, "dehla-table"],
])("the match's game picks its table (%j)", async (data, table) => {
  global.__gameId = "G1";
  global.__app = { api: { get: jest.fn().mockResolvedValue({ data }) } };
  await act(async () => root.render(<GameRoute />));
  expect(container.querySelector(`[data-testid="${table}"]`)).not.toBeNull();
  expect(window.sessionStorage.getItem("dp.gameType.G1")).toBe(data.game_type || "dehla_pakad");
});

test("a known game opens its table without asking the server", async () => {
  window.sessionStorage.setItem("dp.gameType.G2", "bidding");
  global.__gameId = "G2";
  global.__app = { api: { get: jest.fn() } };
  await act(async () => root.render(<GameRoute />));
  expect(container.querySelector('[data-testid="bidding-table"]')).not.toBeNull();
  expect(global.__app.api.get).not.toHaveBeenCalled();
});
