import type { Notifier } from "../../api/types";

/**
 * A notifier whose trades go through the trade queue of the relay: they can
 * wait, be tried again, and RelayPort pauses it when it keeps failing. Every
 * type whose API view has the fields of the queue, so a new one is included.
 */
export type QueuedNotifier = Extract<Notifier, { waitingTradeCount: number | null }>;

export function isQueuedNotifier(notifier: Notifier): notifier is QueuedNotifier {
  return "waitingTradeCount" in notifier;
}

/** What the shared parts of the form say in the words of one type of notifier. */
export interface QueuedNotifierTexts {
  /** What becomes of new trades while RelayPort paused it. */
  newTradesWhilePaused: string;
  /** What to do about a pause whose problem is not known. */
  whatToCheck: string;
  /** What 0 days means: each trade is sent once. */
  tradesNotKept: string;
  /** What becomes of a trade that is kept for some days. */
  tradesKept: string;
  /** What else RelayPort stores, which the choice to keep unsent trades does not cover. */
  whatIsNotCovered: string;
}
