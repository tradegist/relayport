import type { Notifier, RelayId, RelayName, RelaySummary } from "../api/types";

// A Record over the generated union: adding a broker to the backend's
// RelayName fails the typecheck here until it is given a label.
const BROKER_LABELS: Record<RelayName, string> = {
  ibkr: "IBKR",
  kraken: "Kraken",
};

export function brokerLabel(broker: RelayName): string {
  return BROKER_LABELS[broker];
}

function isBroker(value: string): value is RelayName {
  return Object.hasOwn(BROKER_LABELS, value);
}

/**
 * What to call a relay: its name, unless it has none of its own. A relay
 * defined in env is named after its id, and is shown as its broker ("IBKR").
 */
export function relayLabel(relay: RelaySummary): string {
  return relay.name === relay.id ? BROKER_LABELS[relay.broker] : relay.name;
}

/**
 * What to call the relay with this id, among the relays the instance runs.
 *
 * A notifier can still be scoped to a relay that no longer runs (one taken
 * out of RELAYS). Such an id is shown as its broker when it is a broker's
 * name, which is the id of a relay defined in env, and as the id otherwise.
 */
export function relayLabelOfId(id: RelayId, relays: readonly RelaySummary[]): string {
  const relay = relays.find((candidate) => candidate.id === id);
  if (relay !== undefined) return relayLabel(relay);
  return isBroker(id) ? BROKER_LABELS[id] : id;
}

/** The time of day in the user's own time zone. */
export function formatTime(at: string): string {
  return new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

/** Labels as they read inside a sentence: "IBKR", "IBKR and Kraken", "A, B and C". */
export function listInSentence(labels: readonly string[]): string {
  if (labels.length <= 1) return labels.join("");
  return `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`;
}

/** The relays a notifier applies to, for the list: "All relays" or their labels. */
export function scopeLabel(scope: Notifier["relays"], relays: readonly RelaySummary[]): string {
  if (scope === null) return "All relays";
  return scope.map((id) => relayLabelOfId(id, relays)).join(", ");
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

/**
 * Where a notifier sends, as the list shows it: the host of a webhook, the file
 * and the sheet of a Google Sheet notifier. A new type fails the typecheck here until it
 * gets its own text.
 */
export function destinationLabel(notifier: Notifier): string {
  switch (notifier.type) {
    case "webhook":
      return destinationHost(notifier.settings.url);
    case "google_sheet":
      return `${notifier.settings.fileName} › ${notifier.settings.sheetName}`;
  }
}

const TYPE_LABELS: Record<Notifier["type"], string> = {
  webhook: "Webhook",
  google_sheet: "Google Sheet",
};

export function typeLabel(type: Notifier["type"]): string {
  return TYPE_LABELS[type];
}

/** *sentence* with a dot at its end, unless it has its own. */
export function endWithDot(sentence: string): string {
  return /[.!?]$/.test(sentence) ? sentence : `${sentence}.`;
}
