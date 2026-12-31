/** What happens to the trades that wait to be written, in the words the console uses. */

import type { GoogleSheetNotifier } from "../../api/types";

/** *count* is null when it could not be read. */
export function describeSheetPause(count: number | null): string {
  const newTrades = "New trades will not be added to the sheet, now or later.";
  if (count === 0) return newTrades;
  if (count === 1) {
    return (
      `${newTrades} The trade that already waits stays until its time is up, and is ` +
      "written if you turn the notifier on before then."
    );
  }
  const waiting =
    count === null ? "Trades that already wait" : `The ${count} trades that already wait`;
  return (
    `${newTrades} ${waiting} stay until their time is up, and are written if you turn the ` +
    "notifier on before then."
  );
}

export function describeSheetDeletion(count: number | null): string {
  let deleted = "the notifier and its code";
  if (count === null) {
    deleted = "the notifier, its code and any trades that still wait to be written";
  } else if (count === 1) {
    deleted = "the notifier, its code and the trade that still waits to be written";
  } else if (count > 1) {
    deleted = `the notifier, its code and the ${count} trades that still wait to be written`;
  }
  return (
    `This deletes ${deleted}. Your Google Sheet and its rows stay, and the Google account ` +
    "stays connected. This cannot be undone."
  );
}

/** What the form says of the days that a trade is kept. */
export function describeKeepUnsentDays(days: number): string {
  return days === 0
    ? "Each trade is sent once and not saved for later. If that fails, its row can be missing " +
        "from the sheet for good."
    : "If a row cannot be written, RelayPort saves the trade and tries again for this long. " +
        "After that, the trade is deleted from the database and is not added to the sheet.";
}

/**
 * What saving fewer days does to the trades that wait. Null when it does
 * nothing: more days, the same number, or no trade that waits.
 */
export function describeFewerDays(
  days: number,
  savedDays: number,
  waitingCount: number | null,
): string | null {
  if (days >= savedDays || waitingCount === 0) return null;
  if (days === 0) {
    if (waitingCount === null) return "When you save, all trades that wait are given up.";
    return waitingCount === 1
      ? "When you save, the trade that waits is given up."
      : `When you save, all ${waitingCount} trades that wait are given up.`;
  }
  return (
    "This also applies to trades that already wait. When you save, those older than " +
    `${days} day${days === 1 ? "" : "s"} are given up.`
  );
}

/** Shown where a pause is offered instead of a deletion. */
export function describeSheetPauseInstead(count: number | null): string {
  return count === 0
    ? "Pausing instead keeps the notifier and its code. New trades are not added while it is paused."
    : "Pausing instead keeps the notifier, its code and the trades that wait. New trades are not " +
        "added while it is paused.";
}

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
export function findTryOutcome(
  before: GoogleSheetNotifier,
  after: GoogleSheetNotifier,
): TryOutcome {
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
