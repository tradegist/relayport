/** For how many days a notifier keeps the trades it could not send: the values of its form. */

/** As `MAX_KEEP_UNSENT_DAYS` and its default in services/relay_core/notifier/queued_notifier.py. */
export const MAX_KEEP_UNSENT_DAYS = 30;
const DEFAULT_KEEP_UNSENT_DAYS = 7;

/** What the form of every queued notifier holds of it. */
export interface KeepUnsentDaysValues {
  /** Whether a trade that could not be written is kept and tried again. Off is 0 days for the API. */
  keepsUnsentTrades: boolean;
  /** For how many days, while they are kept. Text while the number is being typed. */
  keepUnsentDays: number | string;
}

export function emptyKeepUnsentDaysValues(): KeepUnsentDaysValues {
  return { keepsUnsentTrades: true, keepUnsentDays: DEFAULT_KEEP_UNSENT_DAYS };
}

/** *savedDays* as the API holds them. */
export function toKeepUnsentDaysValues(savedDays: number): KeepUnsentDaysValues {
  const keepsUnsentTrades = savedDays > 0;
  return {
    keepsUnsentTrades,
    // What turning it on proposes, for a notifier that keeps none.
    keepUnsentDays: keepsUnsentTrades ? savedDays : DEFAULT_KEEP_UNSENT_DAYS,
  };
}

/** Whether unsent trades can be kept for this many days: a whole number from 1 to 30. */
export function canBeKeepUnsentDays(days: number): boolean {
  return Number.isInteger(days) && days >= 1 && days <= MAX_KEEP_UNSENT_DAYS;
}

/** The days as a number. Null while they are not one from 1 to 30. */
export function readKeepUnsentDays(value: number | string): number | null {
  const days = typeof value === "string" && value.trim() === "" ? NaN : Number(value);
  return canBeKeepUnsentDays(days) ? days : null;
}

/**
 * The days as the API holds them: 0 while unsent trades are not kept. Null
 * while they are kept and the days are not a number from 1 to 30.
 */
export function findKeepUnsentDays(values: KeepUnsentDaysValues): number | null {
  return values.keepsUnsentTrades ? readKeepUnsentDays(values.keepUnsentDays) : 0;
}

/** What is wrong with the days. Null for nothing. */
export function findKeepUnsentDaysProblem(values: KeepUnsentDaysValues): string | null {
  return findKeepUnsentDays(values) === null
    ? `Enter a number of days from 1 to ${MAX_KEEP_UNSENT_DAYS}`
    : null;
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
