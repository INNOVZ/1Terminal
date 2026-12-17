import test from "node:test";
import assert from "node:assert/strict";
import {
  oppNavId,
  pbuActiveNavId,
  pbuStagedNavId,
  resolveNextCandidateIndex,
  shouldHandleCandidateArrowKey,
  st2NavId,
  universeNavId,
  watchlistNavId,
} from "../app/lib/candidateNavigation.ts";

test("resolveNextCandidateIndex steps down and up and clamps at list boundaries", () => {
  assert.equal(resolveNextCandidateIndex(0, 3, "ArrowDown"), 1);
  assert.equal(resolveNextCandidateIndex(1, 3, "ArrowDown"), 2);
  assert.equal(resolveNextCandidateIndex(2, 3, "ArrowDown"), null);

  assert.equal(resolveNextCandidateIndex(2, 3, "ArrowUp"), 1);
  assert.equal(resolveNextCandidateIndex(1, 3, "ArrowUp"), 0);
  assert.equal(resolveNextCandidateIndex(0, 3, "ArrowUp"), null);
});

test("resolveNextCandidateIndex handles empty lists and unselected states", () => {
  assert.equal(resolveNextCandidateIndex(-1, 0, "ArrowDown"), null);
  assert.equal(resolveNextCandidateIndex(0, 0, "ArrowUp"), null);

  assert.equal(resolveNextCandidateIndex(-1, 4, "ArrowDown"), 0);
  assert.equal(resolveNextCandidateIndex(-1, 4, "ArrowUp"), 3);
  assert.equal(resolveNextCandidateIndex(99, 4, "ArrowDown"), 0);
});

test("shouldHandleCandidateArrowKey allows plain arrow keys and sidebar search input, blocks editors/modals/modifiers", () => {
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", targetTagName: "BODY" }), "ArrowDown");
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowUp", targetTagName: "BUTTON" }), "ArrowUp");
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", targetTagName: "A" }), "ArrowDown");
  assert.equal(
    shouldHandleCandidateArrowKey({
      key: "ArrowDown",
      targetTagName: "INPUT",
      isSidebarSearchInput: true,
    }),
    "ArrowDown",
  );

  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowLeft", targetTagName: "BODY" }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", metaKey: true }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", ctrlKey: true }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", altKey: true }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", shiftKey: true }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", defaultPrevented: true }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", hasOpenModal: true }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", targetTagName: "INPUT" }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", targetTagName: "TEXTAREA" }), null);
  assert.equal(shouldHandleCandidateArrowKey({ key: "ArrowDown", targetTagName: "SELECT" }), null);
  assert.equal(
    shouldHandleCandidateArrowKey({ key: "ArrowDown", targetTagName: "DIV", targetIsContentEditable: true }),
    null,
  );
});

test("nav id helpers normalize symbols and keep namespaces disjoint", () => {
  assert.equal(oppNavId("solusdt"), "opp:SOLUSDT");
  assert.equal(st2NavId("ranked-st2-observer-v2:rs6:62411:GENIUSUSDT"), "st2:ranked-st2-observer-v2:rs6:62411:GENIUSUSDT");
  assert.equal(watchlistNavId("ep-1"), "watchlist:ep-1");
  assert.equal(pbuActiveNavId("pbu-1"), "pbu-active:pbu-1");
  assert.equal(pbuStagedNavId("btcusdt"), "pbu-staged:BTCUSDT");
  assert.equal(universeNavId("ethusdt"), "universe:ETHUSDT");
});

