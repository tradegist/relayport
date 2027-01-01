import { describe, expect, it } from "vitest";

import { describeFewerDays, readKeepUnsentDays } from "./keepUnsentDays";

it.each([
  [0, null],
  [1, 1],
  ["7", 7],
  [30, 30],
  ["", null],
  [" ", null],
  ["x", null],
  [1.5, null],
  [-1, null],
  [31, null],
])("read the days %j as %j", (typed, days) => {
  expect(readKeepUnsentDays(typed)).toBe(days);
});

describe("saving fewer days", () => {
  it.each([
    // days, saved, waiting
    [7, 7, 4],
    [10, 7, 4],
    [3, 7, 0],
    [0, 7, 0],
  ])("%i instead of %i with %i that wait needs no warning", (days, saved, waiting) => {
    expect(describeFewerDays(days, saved, waiting)).toBeNull();
  });

  it.each([
    [0, 1, "When you save, the trade that waits is given up."],
    [0, 4, "When you save, all 4 trades that wait are given up."],
    [0, null, "When you save, all trades that wait are given up."],
  ])("%i days with %j that wait", (days, waiting, text) => {
    expect(describeFewerDays(days, 7, waiting)).toBe(text);
  });

  it.each([4, null])("says which ones go when some days are left (%j wait)", (waiting) => {
    expect(describeFewerDays(1, 7, waiting)).toMatch(/those older than 1 day are given up\.$/);
    expect(describeFewerDays(3, 7, waiting)).toMatch(/those older than 3 days are given up\.$/);
  });
});
