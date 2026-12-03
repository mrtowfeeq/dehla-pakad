// Regression (v1.2.0 Phase 2 change): administrative spectating is silent. Player-facing screens never
// show or read an administrator presence indicator (the server no longer sends one either).
const fs = require("fs");
const path = require("path");

test.each(["GameTable.jsx", "BiddingTable.jsx", "SpectatorView.jsx"])("%s has no administrator presence indicator", (file) => {
  const source = fs.readFileSync(path.join(__dirname, file), "utf8");
  expect(source).not.toMatch(/admin_present|AdminPresenceChip|Administrator watching/);
});
