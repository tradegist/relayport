import type { Notifier, RelayName } from "../api/types";
import { relayListInSentence } from "./format";

/**
 * Which relays have no enabled notifier, so their trades are sent nowhere:
 * none of them, all of them, or the listed ones.
 *
 * A relay with no enabled notifier in scope still receives fills and marks
 * them processed; they are not delivered and are not sent later. The backend
 * does not queue for a disabled or missing notifier.
 */
export type RelaysWithoutNotifier =
  | { kind: "none" }
  // No enabled notifier at all.
  | { kind: "all" }
  // These relays have none in scope.
  | { kind: "relays"; relays: RelayName[] };

/** At least one relay has no enabled notifier: some trades have nowhere to go. */
export type SomeRelaysWithoutNotifier = Exclude<RelaysWithoutNotifier, { kind: "none" }>;

type NotifierScope = Pick<Notifier, "enabled" | "relays">;

export function findRelaysWithoutNotifier(
  relays: readonly RelayName[],
  notifiers: readonly NotifierScope[],
): RelaysWithoutNotifier {
  const enabled = notifiers.filter((notifier) => notifier.enabled);
  if (enabled.length === 0) return { kind: "all" };
  const without = relays.filter(
    (relay) =>
      !enabled.some((notifier) => notifier.relays === null || notifier.relays.includes(relay)),
  );
  return without.length === 0 ? { kind: "none" } : { kind: "relays", relays: without };
}

/**
 * The relays a change would newly leave without a notifier, or `null` when
 * it leaves none.
 *
 * Compares before and after, so a change is not blamed for a relay that
 * already had no notifier.
 */
export function relaysLeftWithoutNotifier(
  relays: readonly RelayName[],
  before: readonly NotifierScope[],
  after: readonly NotifierScope[],
): SomeRelaysWithoutNotifier | null {
  const withoutBefore = findRelaysWithoutNotifier(relays, before);
  const withoutAfter = findRelaysWithoutNotifier(relays, after);
  if (withoutAfter.kind === "none" || withoutBefore.kind === "all") return null;
  if (withoutAfter.kind === "all") return withoutAfter;
  const alreadyWithout = withoutBefore.kind === "relays" ? withoutBefore.relays : [];
  const newlyWithout = withoutAfter.relays.filter((relay) => !alreadyWithout.includes(relay));
  return newlyWithout.length === 0 ? null : { kind: "relays", relays: newlyWithout };
}

/**
 * When the relays are without a notifier, which sets the tense of the text:
 * - `now`: they already are (the banner above the list);
 * - `afterConfirming`: they will be once the operator confirms a dialog;
 * - `afterSaving`: they will be once the operator saves the form.
 */
export type RelaysWithoutNotifierMoment = "now" | "afterConfirming" | "afterSaving";

/** The warning's title: which trades are not sent, or will stop being sent. */
export function summariseRelaysWithoutNotifier(
  withoutNotifier: SomeRelaysWithoutNotifier,
  moment: RelaysWithoutNotifierMoment,
): string {
  const relays =
    withoutNotifier.kind === "all" ? null : relayListInSentence(withoutNotifier.relays);
  if (moment === "now") {
    return relays === null
      ? "No trades are being sent"
      : `Trades from ${relays} are not being sent`;
  }
  const consequence =
    relays === null
      ? "No more trades will be sent"
      : `Trades from ${relays} will no longer be sent`;
  if (moment === "afterConfirming") return consequence;
  return `If you save, ${consequence.charAt(0).toLowerCase()}${consequence.slice(1)}`;
}

/** What it means for the operator's trades, as one sentence pair. */
export function describeRelaysWithoutNotifier(
  withoutNotifier: SomeRelaysWithoutNotifier,
  moment: RelaysWithoutNotifierMoment,
): string {
  const isNow = moment === "now";
  if (withoutNotifier.kind === "all") {
    return isNow
      ? "No notifier is enabled. Trades are still received and marked as processed, " +
          "but they are not sent anywhere and will not be sent later."
      : "No notifier will be left enabled. Trades will still be received and marked as " +
          "processed, but they will not be sent anywhere, and will not be sent later.";
  }
  const names = relayListInSentence(withoutNotifier.relays);
  const isOne = withoutNotifier.relays.length === 1;
  const possessive = isOne ? "Its" : "Their";
  if (isNow) {
    return (
      `${names} ${isOne ? "has" : "have"} no enabled notifier. ${possessive} trades are ` +
      "marked as processed without being sent, and will not be sent later."
    );
  }
  return (
    `${names} will have no enabled notifier. ${possessive} trades will be marked as ` +
    "processed without being sent, and will not be sent later."
  );
}
