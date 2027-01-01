import type { GoogleAccount, Notifier, NotifierListResponse } from "../api/types";
import { describeLimitWait, type LimitWait } from "./tradeQueue/limitWait";
import { isQueuedNotifier } from "./tradeQueue/queuedNotifier";
import { describeRelayPortPause, type RelayPortPause } from "./tradeQueue/relayPortPause";

/**
 * What the notifiers list says about a notifier's deliveries.
 *
 * - `unknown`: the delivery records could not be read. Never shown as "no
 *   deliveries": that would claim something the console does not know.
 * - `paused`: its user turned it off; trades received meanwhile are skipped.
 * - `pausedByRelayPort`: RelayPort turned it off, because it wrote no trade for
 *   days. Trades received meanwhile are skipped too.
 * - `accountNotConnected`: the Google account it writes with is not among the
 *   user's accounts, so nothing can be written until a sheet is chosen again.
 * - `accountAccessEnded`: Google ended the access of that account, so nothing
 *   can be written until it is reconnected.
 * - `noDeliveries`: nothing was ever sent to it (within the retention period).
 * - `noDeliveriesSinceTurnedOn`: its most recent delivery failed before it was
 *   last turned on, which says nothing about the next one.
 * - `retrying`: at least one delivery failed and is waiting for its next retry.
 * - `failing`: its most recent delivery failed and is not being retried.
 * - `waiting`: its trades wait for a limit on writes. Nothing is wrong.
 * - `healthy`: its most recent delivery went through.
 */
export type DeliveryStatus =
  | { kind: "unknown" }
  | { kind: "paused" }
  | { kind: "pausedByRelayPort"; pause: RelayPortPause }
  | { kind: "accountNotConnected"; notDeliveredLast24hCount: number }
  | { kind: "accountAccessEnded"; notDeliveredLast24hCount: number }
  | { kind: "noDeliveries" }
  | { kind: "noDeliveriesSinceTurnedOn"; notDeliveredLast24hCount: number }
  | { kind: "retrying"; retryingCount: number; notDeliveredLast24hCount: number }
  | { kind: "failing"; lastAt: string; notDeliveredLast24hCount: number }
  | {
      kind: "waiting";
      limitWait: LimitWait;
      waitingTradeCount: number | null;
      notDeliveredLast24hCount: number;
    }
  | { kind: "healthy"; lastAt: string; notDeliveredLast24hCount: number };

export type DeliveryStatusKind = DeliveryStatus["kind"];

/**
 * What the account of a notifier keeps it from delivering. Null when nothing
 * does, for a notifier that writes with no account, and while the accounts
 * are not known: the console then claims nothing about them.
 */
function findAccountStatus(
  notifier: Notifier,
  deliverySummaries: NotifierListResponse["deliverySummaries"],
  googleAccounts: readonly GoogleAccount[] | null,
): DeliveryStatus | null {
  if (notifier.type !== "google_sheet" || googleAccounts === null) return null;
  const account = googleAccounts.find((item) => item.id === notifier.settings.connectionId);
  if (account !== undefined && account.endedAt === null) return null;
  // Its waiting trades are lost when their time is up. 0 as well when the
  // records could not be read: the status itself does not come from them.
  const notDeliveredLast24hCount = deliverySummaries?.[notifier.id]?.notDeliveredLast24hCount ?? 0;
  return {
    kind: account === undefined ? "accountNotConnected" : "accountAccessEnded",
    notDeliveredLast24hCount,
  };
}

/** What a limit keeps waiting. Null when nothing waits for one. */
function findWaitingStatus(
  notifier: Notifier,
  notDeliveredLast24hCount: number,
): DeliveryStatus | null {
  if (!isQueuedNotifier(notifier) || notifier.limitWait === null) return null;
  const { limitWait, waitingTradeCount } = notifier;
  return { kind: "waiting", limitWait, waitingTradeCount, notDeliveredLast24hCount };
}

/** Whether a notifier that uses the trade queue was turned on after *at*. False when that is not known. */
function wasTurnedOnAfter(notifier: Notifier, at: string): boolean {
  if (!isQueuedNotifier(notifier) || notifier.turnedOnAt === null) return false;
  return Date.parse(at) < Date.parse(notifier.turnedOnAt);
}

export function findDeliveryStatus(
  notifier: Notifier,
  deliverySummaries: NotifierListResponse["deliverySummaries"],
  /** The Google accounts the user connected. Null while they are not known. */
  googleAccounts: readonly GoogleAccount[] | null,
): DeliveryStatus {
  // Paused comes first: it is true whatever the records say.
  if (!notifier.enabled) {
    const pause = isQueuedNotifier(notifier) ? notifier.pausedByRelayPort : null;
    return pause === null ? { kind: "paused" } : { kind: "pausedByRelayPort", pause };
  }
  // Then the account: its last delivery says nothing about the next one.
  const accountStatus = findAccountStatus(notifier, deliverySummaries, googleAccounts);
  if (accountStatus !== null) return accountStatus;
  if (deliverySummaries === null) return { kind: "unknown" };

  const summary = deliverySummaries[notifier.id];
  if (summary === undefined) return findWaitingStatus(notifier, 0) ?? { kind: "noDeliveries" };

  const { notDeliveredLast24hCount, retryingCount, lastState, lastAt } = summary;
  if (retryingCount > 0) return { kind: "retrying", retryingCount, notDeliveredLast24hCount };
  const hasOldFailure =
    lastState === "failed" && lastAt !== null && wasTurnedOnAfter(notifier, lastAt);
  // Only after the failures: a wait must not hide that something is wrong.
  const waitingStatus = findWaitingStatus(notifier, notDeliveredLast24hCount);
  if (
    waitingStatus !== null &&
    (hasOldFailure || (lastState !== "failed" && lastState !== "retrying"))
  ) {
    return waitingStatus;
  }
  if (hasOldFailure) return { kind: "noDeliveriesSinceTurnedOn", notDeliveredLast24hCount };
  // Only skipped deliveries on record: nothing was ever sent.
  if (lastState === null || lastAt === null) return { kind: "noDeliveries" };
  // Every state is listed, so a new one fails the typecheck here instead of
  // being shown as healthy.
  switch (lastState) {
    case "delivered":
      return { kind: "healthy", lastAt, notDeliveredLast24hCount };
    case "failed":
      return { kind: "failing", lastAt, notDeliveredLast24hCount };
    case "retrying":
      // The count and the last state come from two reads: a delivery that
      // started retrying between them is in the last state only.
      return { kind: "retrying", retryingCount: 1, notDeliveredLast24hCount };
  }
}

const STATUS_LABELS: Record<DeliveryStatusKind, string> = {
  unknown: "Unknown",
  paused: "Paused",
  pausedByRelayPort: "Paused",
  accountNotConnected: "Not connected",
  accountAccessEnded: "Access ended",
  noDeliveries: "No deliveries yet",
  noDeliveriesSinceTurnedOn: "No deliveries yet",
  retrying: "Retrying",
  failing: "Failing",
  waiting: "Waiting",
  healthy: "Healthy",
};

export function deliveryStatusLabel(kind: DeliveryStatusKind): string {
  return STATUS_LABELS[kind];
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/**
 * The line under the status word. `lastAgo` is the age of the last delivery
 * ("3 min ago"); it is passed in so this stays free of the clock.
 */
export function describeDeliveryStatus(status: DeliveryStatus, lastAgo: string): string {
  switch (status.kind) {
    case "unknown":
      return "Delivery records could not be read";
    case "paused":
      return "Trades received while paused are not sent later";
    case "pausedByRelayPort":
      return describeRelayPortPause(status.pause);
    case "accountNotConnected":
      return "Its Google account was disconnected. Choose the Google Sheet again";
    case "accountAccessEnded":
      return "Google ended the access of its account. Reconnect it under Google accounts";
    case "noDeliveries":
      return "Nothing has been sent to it yet";
    case "noDeliveriesSinceTurnedOn":
      return "No delivery since it was turned on";
    case "retrying":
      return `${plural(status.retryingCount, "delivery", "deliveries")} waiting for a retry`;
    case "failing":
      return `Last delivery failed ${lastAgo}`;
    case "waiting":
      return describeLimitWait(status.limitWait, status.waitingTradeCount);
    case "healthy":
      return `Last delivered ${lastAgo}`;
  }
}

/**
 * A second line counting the deliveries the relay gave up on: the trades are
 * marked processed and this notifier never got them. Null when there is none.
 */
export function describeNotDelivered(status: DeliveryStatus): string | null {
  if (!("notDeliveredLast24hCount" in status)) return null;
  if (status.notDeliveredLast24hCount <= 0) return null;
  return `${plural(status.notDeliveredLast24hCount, "lost delivery", "lost deliveries")} in the last 24 h`;
}
