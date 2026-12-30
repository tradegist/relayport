/** What happens to the trades that wait to be written, in the words of the confirmations. */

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
    ? "Each trade is sent once and not kept for later. If that fails, its row can be missing " +
        "from the sheet for good."
    : "If a row cannot be written, RelayPort keeps the trade and tries again for this long. " +
        "After that, the trade is not added to the sheet.";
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
