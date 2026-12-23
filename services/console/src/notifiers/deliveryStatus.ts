import type { Notifier, NotifierListResponse } from "../api/types";

/**
 * What the notifiers list says about a notifier's deliveries.
 *
 * - `unknown`: the delivery records could not be read. Never shown as "no
 *   deliveries": that would claim something the console does not know.
 * - `paused`: the notifier is off; trades received meanwhile are skipped.
 * - `noDeliveries`: nothing was ever sent to it (within the retention period).
 * - `retrying`: at least one delivery failed and is waiting for its next retry.
 * - `failing`: its most recent delivery failed and is not being retried.
 * - `healthy`: its most recent delivery went through.
 */
export type DeliveryStatus =
  | { kind: "unknown" }
  | { kind: "paused" }
  | { kind: "noDeliveries" }
  | { kind: "retrying"; retryingCount: number; notDeliveredLast24hCount: number }
  | { kind: "failing"; lastAt: string; notDeliveredLast24hCount: number }
  | { kind: "healthy"; lastAt: string; notDeliveredLast24hCount: number };

export type DeliveryStatusKind = DeliveryStatus["kind"];

export function findDeliveryStatus(
  notifier: Notifier,
  deliverySummaries: NotifierListResponse["deliverySummaries"],
): DeliveryStatus {
  // Paused comes first: it is true whatever the records say.
  if (!notifier.enabled) return { kind: "paused" };
  if (deliverySummaries === null) return { kind: "unknown" };

  const summary = deliverySummaries[notifier.id];
  if (summary === undefined) return { kind: "noDeliveries" };

  const { notDeliveredLast24hCount, retryingCount, lastState, lastAt } = summary;
  if (retryingCount > 0) return { kind: "retrying", retryingCount, notDeliveredLast24hCount };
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
  noDeliveries: "No deliveries yet",
  retrying: "Retrying",
  failing: "Failing",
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
    case "noDeliveries":
      return "Nothing has been sent to it yet";
    case "retrying":
      return `${plural(status.retryingCount, "delivery", "deliveries")} waiting for a retry`;
    case "failing":
      return `Last delivery failed ${lastAgo}`;
    case "healthy":
      return `Last delivered ${lastAgo}`;
  }
}

/**
 * A second line counting the deliveries the relay gave up on: the trades are
 * marked processed and this notifier never got them. Null when there is none.
 */
export function describeNotDelivered(status: DeliveryStatus): string | null {
  if (status.kind === "unknown" || status.kind === "paused" || status.kind === "noDeliveries") {
    return null;
  }
  if (status.notDeliveredLast24hCount <= 0) return null;
  return `${plural(status.notDeliveredLast24hCount, "failed delivery", "failed deliveries")} in the last 24 h`;
}
