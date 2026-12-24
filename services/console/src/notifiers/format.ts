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

/** The relays as they read inside a sentence: "IBKR", "IBKR and Kraken", "A, B and C". */
export function relayListInSentence(names: readonly RelayName[]): string {
  const labels = names.map(relayLabel);
  if (labels.length <= 1) return labels.join("");
  return `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`;
}

export function scopeLabel(relays: Notifier["relays"]): string {
  return relays === null ? "All relays" : relayListLabel(relays);
}

/** Shown in place of a host that cannot be read out of a stored URL. */
export const UNREADABLE_HOST = "Unreadable URL";

// Captures the authority of a URL as the backend's urlsplit reads it: the
// text after "scheme://" up to the first "/", "?" or "#".
const URL_AUTHORITY_PATTERN = /^[a-z][a-z\d+.-]*:\/\/([^/?#]*)/i;

/**
 * The part of a destination URL that is safe to show in a list: scheme-less
 * host and port, lowercased. A webhook path or query often carries a token,
 * and the "user:password@" before the host can carry a password, so those
 * stay inside the edit form. Never returns the URL itself.
 *
 * Reads the host as the backend does (urlsplit): after the authority's last
 * "@", so it is the host the webhook is sent to. A "\" ends it here, where
 * urlsplit keeps it: this shows less than the backend's host, never more.
 * The browser's `new URL()` is not used: it reads a "\" as a "/", so for
 * "https://user\@hooks.example.com" it would show "user" as the host, and it
 * rejects some hosts the backend accepts (e.g. one with a "|").
 */
export function destinationHost(url: string): string {
  const authority = URL_AUTHORITY_PATTERN.exec(url)?.[1] ?? "";
  const hostAndPort = authority.slice(authority.lastIndexOf("@") + 1).split("\\", 1)[0] ?? "";
  return hostAndPort === "" ? UNREADABLE_HOST : hostAndPort.toLowerCase();
}

const TYPE_LABELS: Record<Notifier["type"], string> = {
  webhook: "Webhook",
};

export function typeLabel(type: Notifier["type"]): string {
  return TYPE_LABELS[type];
}
