import { describe, expect, it } from "vitest";

import { makeGoogleSheetNotifier } from "../../test/fakeApi";
import {
  describeFewerDays,
  describeKeepUnsentDays,
  describeTryOutcome,
  findTryOutcome,
} from "./waitingTrades";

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

it("says that 0 days means one try", () => {
  expect(describeKeepUnsentDays(0)).toMatch(/^Each trade is sent once and not saved for later\./);
  expect(describeKeepUnsentDays(7)).toMatch(/tries again for this long/);
  expect(describeKeepUnsentDays(7)).toMatch(/After that, the trade is deleted from the database/);
});

describe("what became of a try of the waiting trades", () => {
  const problem = { at: "2026-06-01T12:00:00Z", message: "You can only view this file" };
  const before = makeGoogleSheetNotifier({ lastProblem: problem, waitingTradeCount: 30 });
  const after = (changes: Partial<typeof before>) => ({ ...before, ...changes });

  it("is written when nothing waits and nothing is wrong", () => {
    expect(findTryOutcome(before, after({ lastProblem: null, waitingTradeCount: 0 }))).toBe(
      "written",
    );
  });

  it("is being written when fewer wait, with or without a problem", () => {
    expect(findTryOutcome(before, after({ lastProblem: null, waitingTradeCount: 5 }))).toBe(
      "beingWritten",
    );
    // The problem of a delivery stays until its last part is written.
    const laterPart = { ...problem, at: "2026-06-01T12:05:00Z" };
    expect(findTryOutcome(before, after({ lastProblem: laterPart, waitingTradeCount: 5 }))).toBe(
      "beingWritten",
    );
  });

  it("failed again when the problem is a later one", () => {
    const later = { ...problem, at: "2026-06-01T12:05:00Z" };
    expect(findTryOutcome(before, after({ lastProblem: later }))).toBe("failedAgain");
  });

  it("is not known yet when the problem is gone, or an older one shows, and as many wait", () => {
    const older = { at: "2026-06-01T11:00:00Z", message: "This sheet is gone" };
    for (const lastProblem of [null, older]) {
      expect(findTryOutcome(before, after({ lastProblem }))).toBe("notKnownYet");
      // More can wait: trades that arrived meanwhile.
      expect(findTryOutcome(before, after({ lastProblem, waitingTradeCount: 31 }))).toBe(
        "notKnownYet",
      );
    }
  });

  it("is not known yet when nothing changed, or the number cannot be read", () => {
    expect(findTryOutcome(before, after({}))).toBe("notKnownYet");
    expect(findTryOutcome(before, after({ lastProblem: null, waitingTradeCount: null }))).toBe(
      "notKnownYet",
    );
  });

  it("waits for a limit when one keeps it from being made", () => {
    const limitWait = { limit: "rows_per_hour", until: "2026-06-01T13:00:00Z" } as const;
    expect(findTryOutcome(before, after({ limitWait }))).toBe("waitsForLimit");
    expect(findTryOutcome(before, after({ limitWait, lastProblem: null }))).toBe("waitsForLimit");
    // A part was written first.
    expect(findTryOutcome(before, after({ limitWait, waitingTradeCount: 5 }))).toBe("beingWritten");
  });

  it("has a sentence for each", () => {
    expect(describeTryOutcome("written")).toBe("The waiting trades were written.");
    expect(describeTryOutcome("failedAgain")).toBe("Tried again, and it failed again.");
  });
});
