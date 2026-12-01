import assert from "node:assert/strict";
import test from "node:test";
import { policyLabel } from "../app/lib/policyLabel.ts";

test("policy badges show the actual version across baseline and challenger policies", () => {
  for (const [policy, label] of [
    ["atlas-v3.8-publication-safety-1", "ALFA v3.8"],
    ["alfa-v3.8-kinetic-safety-1", "ALFA v3.8"],
    ["alfa-v3.8.1-core-kinetic-1", "ALFA v3.8.1"],
    ["alfa-v3.8-kinetic-local-base-1", "ALFA v3.8"],
    ["alfa-v3.9-bounded-emerging-requalification-1", "ALFA v3.9"],
    ["alfa-v3.10-family-activation-3-monitor-spot-coil", "ALFA v3.10"],
    ["alfa-v3.3-old", "ALFA v3.3"],
    ["atlas-v3.7.1-example", "ALFA v3.7.1"],
  ]) assert.equal(policyLabel(policy), label);
});

test("missing and unrecognized policies never claim a release version", () => {
  for (const value of [undefined, null, "", "unexpected", "alfa-v3.8evil"]) {
    assert.equal(policyLabel(value), "POLICY UNKNOWN");
  }
});
