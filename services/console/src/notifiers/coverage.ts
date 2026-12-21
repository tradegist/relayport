import type { Notifier, RelayName } from "../api/types";
import { relayListLabel } from "./format";

/**
 * Which trades are currently not sent anywhere.
 *
 * A relay with no enabled notifier in scope still receives fills and marks
 * them processed; they are not delivered and are not sent later. The backend
 * does not queue for a disabled or missing notifier.
 */
export type DeliveryGap =
  | { kind: "none" }
  // No enabled notifier at all.
  | { kind: "all" }
  // These relays have none in scope.
  | { kind: "relays"; relays: RelayName[] };

/** A gap that exists: some trades have nowhere to go. */
export type OpenGap = Exclude<DeliveryGap, { kind: "none" }>;

type NotifierScope = Pick<Notifier, "enabled" | "relays">;

export function deliveryGap(
  relays: readonly RelayName[],
  notifiers: readonly NotifierScope[],
): DeliveryGap {
  const enabled = notifiers.filter((notifier) => notifier.enabled);
  if (enabled.length === 0) return { kind: "all" };
  const uncovered = relays.filter(
    (relay) =>
      !enabled.some((notifier) => notifier.relays === null || notifier.relays.includes(relay)),
  );
  return uncovered.length === 0 ? { kind: "none" } : { kind: "relays", relays: uncovered };
}

/**
 * The gap a change would open, or `null` when it opens none.
 *
 * Compares the gap before and after, so a change is not blamed for a gap
 * that already exists.
 */
export function gapOpenedBy(
  relays: readonly RelayName[],
  before: readonly NotifierScope[],
  after: readonly NotifierScope[],
): OpenGap | null {
  const gapBefore = deliveryGap(relays, before);
  const gapAfter = deliveryGap(relays, after);
  if (gapAfter.kind === "none" || gapBefore.kind === "all") return null;
  if (gapAfter.kind === "all") return gapAfter;
  const alreadyUncovered = gapBefore.kind === "relays" ? gapBefore.relays : [];
  const newlyUncovered = gapAfter.relays.filter((relay) => !alreadyUncovered.includes(relay));
  return newlyUncovered.length === 0 ? null : { kind: "relays", relays: newlyUncovered };
}

/** What the gap means for the operator's trades, as one sentence pair. */
export function describeGap(gap: OpenGap): string {
  if (gap.kind === "all") {
    return (
      "No notifier is enabled. Trades are still received and marked as processed, " +
      "but they are not sent anywhere and will not be sent later."
    );
  }
  const names = relayListLabel(gap.relays);
  const verb = gap.relays.length === 1 ? "has" : "have";
  return (
    `${names} ${verb} no enabled notifier. Trades from there are marked as processed ` +
    "without being sent, and will not be sent later."
  );
}
