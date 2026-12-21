import type { Notifier, NotifierCreate, NotifierPatch, RelayName } from "../api/types";
import type { SecretMode } from "../components/form/SecretField";

export interface NotifierFormValues {
  name: string;
  enabled: boolean;
  scope: "all" | "selected";
  relays: RelayName[];
  url: string;
  secretMode: SecretMode;
  secret: string;
  headerName: string;
  headerValueMode: SecretMode;
  headerValue: string;
}

export type FormField = keyof NotifierFormValues;
export type FormErrors = Partial<Record<FormField, string>>;

export const NAME_MAX_LENGTH = 80;

export function emptyFormValues(): NotifierFormValues {
  return {
    name: "",
    enabled: true,
    scope: "all",
    relays: [],
    url: "",
    secretMode: "replace",
    secret: "",
    headerName: "",
    headerValueMode: "replace",
    headerValue: "",
  };
}

export function formValuesFromNotifier(notifier: Notifier): NotifierFormValues {
  return {
    name: notifier.name,
    enabled: notifier.enabled,
    scope: notifier.relays === null ? "all" : "selected",
    relays: notifier.relays ?? [],
    url: notifier.settings.url,
    secretMode: notifier.secrets.secret.isSet ? "keep" : "replace",
    secret: "",
    headerName: notifier.settings.headerName ?? "",
    headerValueMode: notifier.secrets.headerValue.isSet ? "keep" : "replace",
    headerValue: "",
  };
}

/** The relays these values scope the notifier to, as the API holds them: `null` for all relays. */
export function relaysOf(values: NotifierFormValues): RelayName[] | null {
  return values.scope === "all" ? null : values.relays;
}

function sameRelays(a: readonly RelayName[] | null, b: readonly RelayName[] | null): boolean {
  if (a === null || b === null) return a === b;
  return a.length === b.length && a.every((relay) => b.includes(relay));
}

/** Whether a header value will exist after saving these values. */
function willHaveHeaderValue(values: NotifierFormValues): boolean {
  if (values.headerValueMode === "keep") return true;
  return values.headerValueMode === "replace" && values.headerValue.trim() !== "";
}

/**
 * Client-side checks. They only catch what would otherwise be a wasted round
 * trip: the server validates every request again and is the authority.
 */
export function validateForm(values: NotifierFormValues): FormErrors {
  const errors: FormErrors = {};

  const name = values.name.trim();
  if (name === "") errors.name = "Give the notifier a name";
  else if (name.length > NAME_MAX_LENGTH) {
    errors.name = `Use at most ${NAME_MAX_LENGTH} characters`;
  }

  if (values.scope === "selected" && values.relays.length === 0) {
    errors.relays = "Select at least one relay, or apply to all relays";
  }

  const url = values.url.trim();
  if (url === "") errors.url = "Enter the URL to send trades to";
  else if (!/^https?:\/\//i.test(url)) errors.url = "URL must start with http:// or https://";

  if (values.secretMode !== "keep" && values.secret.trim() === "") {
    errors.secret = "Enter the signing secret";
  }

  const headerName = values.headerName.trim();
  if (headerName !== "" && !willHaveHeaderValue(values)) {
    errors.headerValue = "Enter a value for the header, or clear the header name";
  }

  return errors;
}

export function toCreatePayload(values: NotifierFormValues): NotifierCreate {
  const headerName = values.headerName.trim();
  const headerValue = values.headerValue.trim();
  return {
    type: "webhook",
    name: values.name.trim(),
    enabled: values.enabled,
    relays: relaysOf(values),
    settings: {
      url: values.url.trim(),
      headerName: headerName === "" ? null : headerName,
    },
    secrets: {
      secret: values.secret.trim(),
      headerValue: headerName === "" || headerValue === "" ? null : headerValue,
    },
  };
}

/**
 * The changes between a stored notifier and the form, as the API's patch.
 *
 * Only changed fields are sent. For a secret: omitted keeps the stored value,
 * a string replaces it, `null` clears it — so an untouched secret field must
 * stay out of the payload entirely.
 */
export function toPatchPayload(original: Notifier, values: NotifierFormValues): NotifierPatch {
  const patch: NotifierPatch = {};

  const name = values.name.trim();
  if (name !== original.name) patch.name = name;
  if (values.enabled !== original.enabled) patch.enabled = values.enabled;

  const relays = relaysOf(values);
  if (!sameRelays(relays, original.relays)) patch.relays = relays;

  const url = values.url.trim();
  const headerName = values.headerName.trim() === "" ? null : values.headerName.trim();
  if (url !== original.settings.url || headerName !== (original.settings.headerName ?? null)) {
    // `settings` replaces the stored object as a whole.
    patch.settings = { url, headerName };
  }

  const secrets: NonNullable<NotifierPatch["secrets"]> = {};
  if (values.secretMode === "replace" && values.secret.trim() !== "") {
    secrets.secret = values.secret.trim();
  }
  if (headerName !== null) {
    if (values.headerValueMode === "replace" && values.headerValue.trim() !== "") {
      secrets.headerValue = values.headerValue.trim();
    } else if (values.headerValueMode === "clear") {
      secrets.headerValue = null;
    }
  }
  // With the header name removed the server drops the stored value itself.
  if (Object.keys(secrets).length > 0) patch.secrets = secrets;

  return patch;
}

export function isEmptyPatch(patch: NotifierPatch): boolean {
  return Object.keys(patch).length === 0;
}

// Server field paths (services/relay_core/console/models.py) → form fields.
const SERVER_FIELDS: Readonly<Record<string, FormField>> = {
  name: "name",
  enabled: "enabled",
  relays: "relays",
  "settings.url": "url",
  "settings.headerName": "headerName",
  "secrets.secret": "secret",
  "secrets.headerValue": "headerValue",
};

/**
 * Place the server's validation errors on the form.
 *
 * Returns the errors that belong to a field, and the messages of those that
 * do not match any — which the caller must still show, so none is lost.
 */
export function mapServerErrors(fields: Readonly<Record<string, string>>): {
  errors: FormErrors;
  unmapped: string[];
} {
  const errors: FormErrors = {};
  const unmapped: string[] = [];
  for (const [path, message] of Object.entries(fields)) {
    // "relays.0" (one bad entry) belongs to the relays field.
    const field = SERVER_FIELDS[path] ?? SERVER_FIELDS[path.replace(/\.\d+$/, "")];
    if (field === undefined) unmapped.push(`${path}: ${message}`);
    else errors[field] ??= message;
  }
  return { errors, unmapped };
}
