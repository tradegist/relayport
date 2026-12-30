import type { Notifier } from "../api/types";
import {
  describeSheetDeletion,
  describeSheetPause,
  describeSheetPauseInstead,
} from "./googleSheet/waitingTrades";

// What the confirmations say of a pause and a deletion depends on the type:
// only some keep trades that wait. A new type fails the typecheck here until
// it has its own texts.

/** Whether a pause changes what happens to trades the notifier already has. */
export function pauseAffectsWaitingTrades(notifier: Notifier): boolean {
  switch (notifier.type) {
    case "webhook":
      return false;
    case "google_sheet":
      // Also when the number is not known.
      return notifier.waitingTradeCount !== 0;
  }
}

/** Null when the warning about relays left without a notifier says it all. */
export function describePause(notifier: Notifier): string | null {
  switch (notifier.type) {
    case "webhook":
      return null;
    case "google_sheet":
      return describeSheetPause(notifier.waitingTradeCount);
  }
}

export function describeDeletion(notifier: Notifier): string {
  switch (notifier.type) {
    case "webhook":
      return "This deletes the notifier along with its settings and secrets. This cannot be undone.";
    case "google_sheet":
      return describeSheetDeletion(notifier.waitingTradeCount);
  }
}

/** *leavesRelaysWithoutNotifier*: pausing it stops the trades of some relays. */
export function describePauseInstead(
  notifier: Notifier,
  leavesRelaysWithoutNotifier: boolean,
): string {
  switch (notifier.type) {
    case "webhook":
      return leavesRelaysWithoutNotifier
        ? "Pausing instead keeps the settings, but trades are not sent while it is paused either."
        : "Pausing instead keeps the settings and stops sending to it.";
    case "google_sheet":
      return describeSheetPauseInstead(notifier.waitingTradeCount);
  }
}
