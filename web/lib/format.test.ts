import { expect, test } from "vitest";
import { block, ms, ticks } from "./format";

test("durations use readable units", () => {
  expect([null, 1.234, 31.3, 2222.9, 125_000].map(ms)).toEqual(["–", "1.2 ms", "31 ms", "2.2 s", "2 min 5 s"]);
});

test("no sampled block is not reported as an exact zero", () => {
  expect([0, 31.3, null].map(block)).toEqual(["none seen", "31 ms", "–"]);
});

test("axis always covers the data with even steps", () => {
  for (const max of [0, 1, 7, 16, 31, 999, 2223, 48_000]) {
    const t = ticks(max);
    expect(t.at(-1)).toBeGreaterThanOrEqual(max);
    expect(t[2]! - t[1]!).toBeCloseTo(t[1]! - t[0]!);
  }
});
