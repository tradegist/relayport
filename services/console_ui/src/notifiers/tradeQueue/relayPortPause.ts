/** What the console says of a notifier that RelayPort pauses because it writes no trade. */

import type { Notifier } from "../../api/types";
import { formatTime } from "../format";
import { isQueuedNotifier, type QueuedNotifier, type QueuedNotifierTexts } from "./queuedNotifier";

export type RelayPortPause = NonNullable<QueuedNotifier["pausedByRelayPort"]>;

/** The day in the user's own time zone: "7 January", or "7 Jan" when *month* is short. */
function formatDay(at: string, month: "long" | "short"): string {
  return new Date(at).toLocaleDateString("en-GB", { day: "numeric", month });
}

function formatDays(days: number): string {
  return `${days} day${days === 1 ? "" : "s"}`;
}

/** The line of the list under "Paused". */
export function describeRelayPortPause({ at, afterDays }: RelayPortPause): string {
  return (
    `RelayPort paused it on ${formatDay(at, "short")}: no trade could be written for ` +
    formatDays(afterDays)
  );
}

export function relayPortPauseTitle({ at }: RelayPortPause): string {
  return `RelayPort paused this notifier on ${formatDay(at, "long")}`;
}

/** What the pause means for the trades. *waitingTradeCount* is null when it could not be read. */
export function describeTradesOfRelayPortPause(
  { afterDays }: RelayPortPause,
  {
    waitingTradeCount,
    isProblemShown,
    texts,
  }: { waitingTradeCount: number | null; isProblemShown: boolean; texts: QueuedNotifierTexts },
): string {
  const sentences = [
    `No trade could be written for ${formatDays(afterDays)}.`,
    texts.newTradesWhilePaused,
    isProblemShown ? "Fix the problem, then turn the notifier on." : texts.whatToCheck,
  ];
  if (waitingTradeCount === 1) {
    sentences.push("The trade that still waits is written if you do so before its time is up.");
  } else if (waitingTradeCount !== 0) {
    const waiting =
      waitingTradeCount === null
        ? "Trades that still wait"
        : `The ${waitingTradeCount.toLocaleString("en")} trades that still wait`;
    sentences.push(`${waiting} are written if you do so before their time is up.`);
  }
  return sentences.join(" ");
}

/** Said during about a day before RelayPort pauses a notifier. */
function describeComingPause(pausesAt: string): string {
  return (
    `Will be paused after ${formatDay(pausesAt, "short")}, ${formatTime(pausesAt)} ` +
    "if no trade can be written"
  );
}

/** The line of the list about a pause to come. Null when none is. */
export function findComingPause(notifier: Notifier): string | null {
  return isQueuedNotifier(notifier) && notifier.enabled && notifier.pausesAt !== null
    ? describeComingPause(notifier.pausesAt)
    : null;
}

/** Whether the form explains a pause by RelayPort, made or to come, with the last problem in it. */
export function hasRelayPortPauseNote(notifier: QueuedNotifier): boolean {
  return notifier.pausedByRelayPort !== null || findComingPause(notifier) !== null;
}
