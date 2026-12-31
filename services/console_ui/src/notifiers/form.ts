import type { Notifier, NotifierPatch, RelayId } from "../api/types";

/** What the form of every notifier type holds. Each type adds its own fields. */
export interface SharedFormValues {
  name: string;
  enabled: boolean;
  scope: "all" | "selected";
  relays: RelayId[];
}

export type FormErrors<Values> = Partial<Record<keyof Values, string>>;

export const NAME_MAX_LENGTH = 80;

export function emptySharedValues(): SharedFormValues {
  return { name: "", enabled: true, scope: "all", relays: [] };
}

export function sharedValuesFromNotifier(notifier: Notifier): SharedFormValues {
  return {
    name: notifier.name,
    enabled: notifier.enabled,
    scope: notifier.relays === null ? "all" : "selected",
    relays: notifier.relays ?? [],
  };
}

/** The relays these values scope the notifier to, as the API holds them: `null` for all relays. */
export function relaysOf(values: SharedFormValues): RelayId[] | null {
  return values.scope === "all" ? null : values.relays;
}

function sameRelays(a: readonly RelayId[] | null, b: readonly RelayId[] | null): boolean {
  if (a === null || b === null) return a === b;
  return a.length === b.length && a.every((relay) => b.includes(relay));
}

/**
 * Client-side checks. They only catch what would otherwise be a wasted round
 * trip: the server validates every request again and is the authority.
 */
export function validateSharedValues(values: SharedFormValues): FormErrors<SharedFormValues> {
  const errors: FormErrors<SharedFormValues> = {};

  const name = values.name.trim();
  if (name === "") errors.name = "Give the notifier a name";
  else if (name.length > NAME_MAX_LENGTH) {
    errors.name = `Use at most ${NAME_MAX_LENGTH} characters`;
  }

  if (values.scope === "selected" && values.relays.length === 0) {
    errors.relays = "Select at least one relay, or apply to all relays";
  }

  return errors;
}

/** What two names share when a person would take them for the same one, as the API compares them. */
function toNameKey(name: string): string {
  return name.trim().toLowerCase();
}

/**
 * Whether another notifier of the same type has this name: two of them could
 * not be told apart in the list or in an email. Capitals and the spaces around
 * a name make no difference. *others* are the user's notifiers without the one
 * that is being named. The API refuses such a name too, and is the authority.
 */
export function isNameInUse(
  name: string,
  type: Notifier["type"],
  others: readonly Pick<Notifier, "type" | "name">[],
): boolean {
  const nameKey = toNameKey(name);
  return others.some((other) => other.type === type && toNameKey(other.name) === nameKey);
}

/** The changes to the shared fields, as a part of the API's patch. Only changed fields are in it. */
export function findSharedChanges(
  original: Notifier,
  values: SharedFormValues,
): Pick<NotifierPatch, "name" | "enabled" | "relays"> {
  const changes: Pick<NotifierPatch, "name" | "enabled" | "relays"> = {};

  const name = values.name.trim();
  if (name !== original.name) changes.name = name;
  if (values.enabled !== original.enabled) changes.enabled = values.enabled;

  const relays = relaysOf(values);
  if (!sameRelays(relays, original.relays)) changes.relays = relays;

  return changes;
}

/** Whether a patch changes nothing. Every patch names the notifier's type, which is no change. */
export function isEmptyPatch(patch: NotifierPatch): boolean {
  return Object.keys(patch).every((field) => field === "type");
}

/** Server field paths (services/relay_core/console/models.py) → form fields. */
export type ServerFields<Values> = Readonly<Record<string, keyof Values>>;

export const SHARED_SERVER_FIELDS: ServerFields<SharedFormValues> = {
  name: "name",
  enabled: "enabled",
  relays: "relays",
};

/**
 * Place the server's validation errors on the form.
 *
 * Returns the errors that belong to a field, and the messages of those that
 * do not match any — which the caller must still show, so none is lost.
 */
export function mapServerErrors<Values>(
  fields: Readonly<Record<string, string>>,
  serverFields: ServerFields<Values>,
): {
  errors: FormErrors<Values>;
  unmapped: string[];
} {
  const errors: FormErrors<Values> = {};
  const unmapped: string[] = [];
  for (const [path, message] of Object.entries(fields)) {
    // "relays.0" (one bad entry) belongs to the relays field.
    const field = serverFields[path] ?? serverFields[path.replace(/\.\d+$/, "")];
    if (field === undefined) unmapped.push(`${path}: ${message}`);
    else errors[field] ??= message;
  }
  return { errors, unmapped };
}
