import type { QueuedNotifier } from "./queuedNotifier";

/**
 * What became of a try of the waiting trades that the user asked for.
 *
 * - `written`: no trade waits any more.
 * - `beingWritten`: some were written.
 * - `failedAgain`: the try ended with a problem of its own.
 * - `waitsForLimit`: a limit on writes keeps it from being made for now.
 * - `notKnownYet`: the answer came before the try showed anything. A problem
 *   that is gone shows nothing by itself: one of this RelayPort ends when the
 *   try is asked for, and an older one can then come to light.
 */
export type TryOutcome =
  "written" | "beingWritten" | "failedAgain" | "waitsForLimit" | "notKnownYet";

/** *before* is the notifier when the try was asked for, *after* as the answer gave it. */
export function findTryOutcome(before: QueuedNotifier, after: QueuedNotifier): TryOutcome {
  const waitedBefore = before.waitingTradeCount;
  const waitsNow = after.waitingTradeCount;
  // The number could not be read: nothing is claimed.
  if (waitsNow === null) return "notKnownYet";
  if (waitsNow === 0 && after.lastProblem === null) return "written";
  if (waitedBefore !== null && waitsNow < waitedBefore) return "beingWritten";
  if (after.limitWait !== null) return "waitsForLimit";
  if (after.lastProblem === null) return "notKnownYet";
  const isNewProblem =
    before.lastProblem === null ||
    Date.parse(after.lastProblem.at) > Date.parse(before.lastProblem.at);
  return isNewProblem ? "failedAgain" : "notKnownYet";
}

const TRY_OUTCOME_TEXTS: Record<TryOutcome, string> = {
  written: "The waiting trades were written.",
  beingWritten: "It works again: the waiting trades are being written.",
  failedAgain: "Tried again, and it failed again.",
  waitsForLimit:
    "Not tried yet, because too many rows were sent. The waiting trades are tried on their own.",
  notKnownYet:
    "The waiting trades are being tried. Close this form to see on the dashboard what became " +
    "of them.",
};

export function describeTryOutcome(outcome: TryOutcome): string {
  return TRY_OUTCOME_TEXTS[outcome];
}
