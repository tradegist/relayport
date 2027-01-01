import { describe, expect, it } from "vitest";

import { makeGoogleSheetNotifier } from "../../test/fakeApi";
import { describeTryOutcome, findTryOutcome } from "./tryOutcome";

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
