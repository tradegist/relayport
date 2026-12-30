import { describe, expect, it } from "vitest";

import { makeGoogleAccount } from "../../test/fakeGoogle";
import type { SignInMessage } from "./signInChannel";
import { parseSignInMessage } from "./signInChannel";

const problem = { notifierId: "s1", notifierName: "Journal", wasChecked: true, message: "gone" };
const result = {
  connection: makeGoogleAccount({ notifiers: [{ id: "s1", name: "Journal" }] }),
  spreadsheet: { id: "f1", name: "Trades" },
  fileProblems: [problem],
};

describe("parseSignInMessage", () => {
  it("accepts every message the console sends", () => {
    const messages: SignInMessage[] = [
      { kind: "received", attemptId: "a1" },
      { kind: "ended", attemptId: "a1", end: { kind: "completed", result } },
      {
        kind: "ended",
        attemptId: "a1",
        end: { kind: "completed", result: { ...result, spreadsheet: null, fileProblems: [] } },
      },
      { kind: "ended", attemptId: "a1", end: { kind: "cancelled" } },
      { kind: "ended", attemptId: "a1", end: { kind: "failedAtGoogle" } },
      { kind: "ended", attemptId: "a1", end: { kind: "sessionEnded" } },
      { kind: "ended", attemptId: "a1", end: { kind: "refused", message: "no" } },
    ];
    for (const message of messages) expect(parseSignInMessage(message)).toEqual(message);
  });

  it("drops anything else, down to a wrong value deep in the result", () => {
    const completed = (changed: unknown) => ({
      kind: "ended",
      attemptId: "a1",
      end: { kind: "completed", result: changed },
    });
    for (const data of [
      null,
      "ended",
      [],
      { kind: "ended", end: { kind: "cancelled" } },
      { kind: "other", attemptId: "a1" },
      { kind: "ended", attemptId: 1, end: { kind: "cancelled" } },
      { kind: "ended", attemptId: "a1", end: { kind: "other" } },
      { kind: "ended", attemptId: "a1", end: { kind: "refused", message: { html: "x" } } },
      completed(null),
      completed({ ...result, connection: { ...result.connection, email: 1 } }),
      completed({ ...result, connection: { ...result.connection, notifiers: [{ id: "s1" }] } }),
      completed({ ...result, spreadsheet: { id: "f1" } }),
      completed({ ...result, fileProblems: [{ ...problem, wasChecked: "yes" }] }),
      completed({ ...result, fileProblems: undefined }),
    ]) {
      expect(parseSignInMessage(data), JSON.stringify(data)).toBeNull();
    }
  });
});
