import type { Notifier, RelayName } from "../api/types";

// A Record over the generated union: adding a relay to the backend's
// RelayName fails the typecheck here until it is given a label.
const RELAY_LABELS: Record<RelayName, string> = {
  ibkr: "IBKR",
  kraken: "Kraken",
};

export function relayLabel(name: RelayName): string {
  return RELAY_LABELS[name];
}

export function relayListLabel(names: readonly RelayName[]): string {
  return names.map(relayLabel).join(", ");
}

export function scopeLabel(relays: Notifier["relays"]): string {
  return relays === null ? "All relays" : relayListLabel(relays);
}

/**
 * The part of a destination URL that is safe to show in a list: scheme-less
 * host and port. A webhook path or query often carries a token, so those
 * stay inside the edit form.
 */
export function destinationHost(url: string): string {
  try {
    return new URL(url).host || url;
  } catch {
    return url;
  }
}

const TYPE_LABELS: Record<Notifier["type"], string> = {
  webhook: "Webhook",
};

export function typeLabel(type: Notifier["type"]): string {
  return TYPE_LABELS[type];
}
