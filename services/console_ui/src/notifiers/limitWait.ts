/** What the console says while a notifier's trades wait for a limit on writes. */

import type { GoogleSheetNotifier } from "../api/types";

export type LimitWait = NonNullable<GoogleSheetNotifier["limitWait"]>;

/** As `MAX_ROWS_PER_HOUR` in services/relay_core/deliveries/trade_queue/limits.py. */
const MAX_ROWS_PER_HOUR = 1_000;

function formatCount(count: number): string {
  return count.toLocaleString("en-US");
}

/** The time of day in the user's own time zone. A wait lasts an hour at most. */
function formatTime(at: string): string {
  return new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

/** How many trades wait, and why. *waitingTradeCount* is null when it could not be read. */
export function describeLimitWait(wait: LimitWait, waitingTradeCount: number | null): string {
  const waiting =
    waitingTradeCount === 1
      ? "1 trade waits."
      : `${waitingTradeCount === null ? "Some" : formatCount(waitingTradeCount)} trades wait.`;
  // Every limit is listed, so a new one fails the typecheck here.
  switch (wait.limit) {
    case "rows_per_hour":
      return `${waiting} At most ${formatCount(MAX_ROWS_PER_HOUR)} rows are written per hour.`;
    case "writes_per_minute":
      return `${waiting} Too many rows were sent in the last minute.`;
  }
}

/** When the trades that wait are written. */
export function describeNextWrite(wait: LimitWait, waitingTradeCount: number | null): string {
  switch (wait.limit) {
    case "rows_per_hour":
      return `Next ones at about ${formatTime(wait.until)}`;
    case "writes_per_minute":
      return `${waitingTradeCount === 1 ? "It is" : "They are"} written shortly`;
  }
}
