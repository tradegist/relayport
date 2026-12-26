import type { WebhookNotifier, WebhookNotifierCreate, WebhookNotifierPatch } from "../../api/types";
import type { SecretMode } from "../../components/form/SecretField";
import type { FormErrors, ServerFields, SharedFormValues } from "../form";
import {
  emptySharedValues,
  findSharedChanges,
  relaysOf,
  SHARED_SERVER_FIELDS,
  sharedValuesFromNotifier,
  validateSharedValues,
} from "../form";

export interface WebhookFormValues extends SharedFormValues {
  url: string;
  secretMode: SecretMode;
  secret: string;
  headerName: string;
  headerValueMode: SecretMode;
  headerValue: string;
}

export function emptyWebhookValues(): WebhookFormValues {
  return {
    ...emptySharedValues(),
    url: "",
    secretMode: "replace",
    secret: "",
    headerName: "",
    headerValueMode: "replace",
    headerValue: "",
  };
}

export function webhookValuesFromNotifier(notifier: WebhookNotifier): WebhookFormValues {
  return {
    ...sharedValuesFromNotifier(notifier),
    url: notifier.settings.url,
    secretMode: notifier.secrets.secret.isSet ? "keep" : "replace",
    secret: "",
    headerName: notifier.settings.headerName ?? "",
    headerValueMode: notifier.secrets.headerValue.isSet ? "keep" : "replace",
    headerValue: "",
  };
}

/** Whether a header value will exist after saving these values. */
function willHaveHeaderValue(values: WebhookFormValues): boolean {
  if (values.headerValueMode === "keep") return true;
  return values.headerValueMode === "replace" && values.headerValue.trim() !== "";
}

export function validateWebhookValues(values: WebhookFormValues): FormErrors<WebhookFormValues> {
  const errors: FormErrors<WebhookFormValues> = validateSharedValues(values);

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

export function toWebhookCreatePayload(values: WebhookFormValues): WebhookNotifierCreate {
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
 * The changes between a stored webhook and the form, as the API's patch.
 *
 * Only the type and the changed fields are sent. For a secret: omitted keeps
 * the stored value, a string replaces it, `null` clears it — so an untouched
 * secret field must stay out of the payload entirely.
 */
export function toWebhookPatchPayload(
  original: WebhookNotifier,
  values: WebhookFormValues,
): WebhookNotifierPatch {
  const patch: WebhookNotifierPatch = { type: "webhook", ...findSharedChanges(original, values) };

  const url = values.url.trim();
  const headerName = values.headerName.trim() === "" ? null : values.headerName.trim();
  if (url !== original.settings.url || headerName !== (original.settings.headerName ?? null)) {
    // `settings` replaces the stored object as a whole.
    patch.settings = { url, headerName };
  }

  const secrets: NonNullable<WebhookNotifierPatch["secrets"]> = {};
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

export const WEBHOOK_SERVER_FIELDS: ServerFields<WebhookFormValues> = {
  ...SHARED_SERVER_FIELDS,
  "settings.url": "url",
  "settings.headerName": "headerName",
  "secrets.secret": "secret",
  "secrets.headerValue": "headerValue",
};
