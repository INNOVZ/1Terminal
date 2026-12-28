import assert from "node:assert/strict";
import test from "node:test";
import { parseWatchlistTab, watchlistTabHref } from "../app/lib/watchlistTab.ts";

test("parseWatchlistTab resolves supported tabs and defaults unknown values to auto", () => {
  assert.equal(parseWatchlistTab("auto"), "auto");
  assert.equal(parseWatchlistTab("st2"), "st2");
  assert.equal(parseWatchlistTab("shadow"), "shadow");
  assert.equal(parseWatchlistTab("personal"), "personal");
  assert.equal(parseWatchlistTab(null), "auto");
  assert.equal(parseWatchlistTab(undefined), "auto");
  assert.equal(parseWatchlistTab("other"), "auto");
});

test("watchlistTabHref builds canonical URLs for every Watchlist workspace tab", () => {
  assert.equal(watchlistTabHref("auto"), "/watchlist");
  assert.equal(watchlistTabHref("st2"), "/watchlist?tab=st2");
  assert.equal(watchlistTabHref("shadow"), "/watchlist?tab=shadow");
  assert.equal(watchlistTabHref("personal"), "/watchlist?tab=personal");
});

