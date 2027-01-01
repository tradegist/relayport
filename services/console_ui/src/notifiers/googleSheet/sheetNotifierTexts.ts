/** What the console says of a Google Sheet notifier and its trades. */

import type { QueuedNotifierTexts } from "../tradeQueue/queuedNotifier";

export const SHEET_QUEUE_TEXTS: QueuedNotifierTexts = {
  newTradesWhilePaused: "New trades are not added to the sheet, now or later.",
  whatToCheck: "Check the Google account, the sheet and your code, then turn the notifier on.",
  tradesNotKept:
    "Each trade is sent once and not saved for later. If that fails, its row can be missing " +
    "from the sheet for good.",
  tradesKept:
    "If a row cannot be written, RelayPort saves the trade and tries again for this long. " +
    "After that, the trade is deleted from the database and is not added to the sheet.",
  // "Below" and "above" are where the sheet form has these switches.
  whatIsNotCovered:
    "This does not cover three other things: the last error of your code (you can turn that " +
    "off below), the latest trade of each relay and source, kept for the preview (you can " +
    "turn that off above), and a log of all fills, kept for 30 days. The administrator of " +
    "this RelayPort can read that log. It holds what RelayPort knows of each fill and trade, " +
    "such as the symbol, side, volume, price, cost, fee, time, and order and execution " +
    "numbers, but not the raw data of your broker.",
};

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

/** Shown where a pause is offered instead of a deletion. */
export function describeSheetPauseInstead(count: number | null): string {
  return count === 0
    ? "Pausing instead keeps the notifier and its code. New trades are not added while it is paused."
    : "Pausing instead keeps the notifier, its code and the trades that wait. New trades are not " +
        "added while it is paused.";
}
