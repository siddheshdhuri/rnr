import assert from "node:assert/strict";
import test from "node:test";
import { fastingZone } from "../src/fastingZones.ts";

test("illustrative timeline changes at the stated hour boundaries", () => {
  const cases = [
    [0, "Fed state"],
    [4, "Post-absorptive"],
    [8, "Early fat burning"],
    [12, "Peak fat burning"],
    [16, "Early ketosis"],
    [20, "Established ketosis"],
    [24, "Deep ketosis & autophagy"],
  ];
  for (const [hours, label] of cases) {
    assert.equal(fastingZone(hours * 3600)?.label, label);
  }
  for (let i = 1; i < cases.length; i++) {
    assert.equal(fastingZone(cases[i][0] * 3600 - 1)?.label, cases[i - 1][1]);
  }
  assert.equal(fastingZone(36 * 3600 - 1)?.label, "Deep ketosis & autophagy");
  assert.equal(fastingZone(36 * 3600), undefined);
  assert.equal(fastingZone(100 * 3600), undefined);
});

test("invalid or future-start elapsed times have no timeline label", () => {
  for (const elapsed of [-1, Number.NaN, Number.POSITIVE_INFINITY]) {
    assert.equal(fastingZone(elapsed), undefined);
  }
});
