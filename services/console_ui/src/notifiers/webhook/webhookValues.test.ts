import { describe, expect, it } from "vitest";

import { makeNotifier } from "../../test/fakeApi";
import { isEmptyPatch, mapServerErrors } from "../form";
import type { WebhookFormValues } from "./webhookValues";
import {
  emptyWebhookValues,
  WEBHOOK_SERVER_FIELDS,
  webhookValuesFromNotifier,
  toWebhookCreatePayload,
  toWebhookPatchPayload,
  validateWebhookValues,
} from "./webhookValues";

function filled(overrides: Partial<WebhookFormValues> = {}): WebhookFormValues {
  return {
    ...emptyWebhookValues(),
    name: "Prod hook",
    url: "https://example.com/webhook",
    secret: "signing-secret",
    ...overrides,
  };
}

describe("validateWebhookValues", () => {
  it("accepts a complete new notifier", () => {
    expect(validateWebhookValues(filled())).toEqual({});
  });

  it("requires a name, a URL and a signing secret", () => {
    expect(validateWebhookValues(emptyWebhookValues())).toEqual({
      name: "Give the notifier a name",
      url: "Enter the URL to send trades to",
      secret: "Enter the signing secret",
    });
  });

  it("rejects a URL that is not http(s)", () => {
    expect(validateWebhookValues(filled({ url: "ftp://example.com" })).url).toBe(
      "URL must start with http:// or https://",
    );
  });

  it("requires a relay when the scope is a selection", () => {
    expect(validateWebhookValues(filled({ scope: "selected", relays: [] })).relays).toBeDefined();
    expect(validateWebhookValues(filled({ scope: "selected", relays: ["ibkr"] }))).toEqual({});
  });

  it("does not ask again for a stored secret that is kept", () => {
    expect(validateWebhookValues(filled({ secretMode: "keep", secret: "" }))).toEqual({});
  });

  it("requires a header value when a header name is given", () => {
    expect(
      validateWebhookValues(filled({ headerName: "Authorization" })).headerValue,
    ).toBeDefined();
    expect(
      validateWebhookValues(filled({ headerName: "Authorization", headerValueMode: "clear" }))
        .headerValue,
    ).toBeDefined();
    expect(
      validateWebhookValues(filled({ headerName: "Authorization", headerValueMode: "keep" })),
    ).toEqual({});
  });
});

describe("toWebhookCreatePayload", () => {
  it("trims values and scopes to all relays by default", () => {
    expect(
      toWebhookCreatePayload(
        filled({ name: "  Prod hook ", url: " https://example.com/webhook " }),
      ),
    ).toEqual({
      type: "webhook",
      name: "Prod hook",
      enabled: true,
      relays: null,
      settings: { url: "https://example.com/webhook", headerName: null },
      secrets: { secret: "signing-secret", headerValue: null },
    });
  });

  it("sends the selected relays and the custom header", () => {
    const payload = toWebhookCreatePayload(
      filled({
        scope: "selected",
        relays: ["kraken"],
        headerName: "Authorization",
        headerValue: "Bearer abc",
      }),
    );

    expect(payload.relays).toEqual(["kraken"]);
    expect(payload.settings.headerName).toBe("Authorization");
    expect(payload.secrets.headerValue).toBe("Bearer abc");
  });

  it("drops a header value typed without a header name", () => {
    expect(
      toWebhookCreatePayload(filled({ headerValue: "orphan" })).secrets.headerValue,
    ).toBeNull();
  });
});

describe("toWebhookPatchPayload", () => {
  const stored = makeNotifier({
    settings: {
      url: "https://example.com/webhook",
      headerName: "Authorization",
    },
    secrets: {
      secret: { isSet: true, hint: "a3f9" },
      headerValue: { isSet: true, hint: null },
    },
  });
  const untouched = webhookValuesFromNotifier(stored);

  it("is empty when nothing changed", () => {
    const patch = toWebhookPatchPayload(stored, untouched);

    expect(patch).toEqual({ type: "webhook" });
    expect(isEmptyPatch(patch)).toBe(true);
  });

  it("sends only the field that changed, and never an untouched secret", () => {
    expect(toWebhookPatchPayload(stored, { ...untouched, name: "Renamed" })).toEqual({
      type: "webhook",
      name: "Renamed",
    });
  });

  it("sends a replaced signing secret", () => {
    expect(
      toWebhookPatchPayload(stored, {
        ...untouched,
        secretMode: "replace",
        secret: " new-secret ",
      }),
    ).toEqual({ type: "webhook", secrets: { secret: "new-secret" } });
  });

  it("sends null to clear the header value", () => {
    expect(toWebhookPatchPayload(stored, { ...untouched, headerValueMode: "clear" })).toEqual({
      type: "webhook",
      secrets: { headerValue: null },
    });
  });

  it("tells all relays (null) from a selection", () => {
    expect(
      toWebhookPatchPayload(stored, {
        ...untouched,
        scope: "selected",
        relays: ["ibkr"],
      }),
    ).toEqual({ type: "webhook", relays: ["ibkr"] });

    const scoped = makeNotifier({ relays: ["ibkr"] });
    expect(
      toWebhookPatchPayload(scoped, {
        ...webhookValuesFromNotifier(scoped),
        scope: "all",
      }),
    ).toEqual({ type: "webhook", relays: null });
  });

  it("does not report a reordered selection as a change", () => {
    const scoped = makeNotifier({ relays: ["ibkr", "kraken"] });

    expect(
      toWebhookPatchPayload(scoped, {
        ...webhookValuesFromNotifier(scoped),
        relays: ["kraken", "ibkr"],
      }),
    ).toEqual({ type: "webhook" });
  });

  it("sends settings whole, and leaves the header value to the server when the name is removed", () => {
    expect(toWebhookPatchPayload(stored, { ...untouched, headerName: "" })).toEqual({
      type: "webhook",
      settings: { url: "https://example.com/webhook", headerName: null },
    });
  });
});

describe("mapServerErrors", () => {
  it("places server field paths on form fields", () => {
    expect(
      mapServerErrors(
        {
          "settings.url": "URL has no host",
          "secrets.secret": "String should have at least 1 character",
          "relays.0": "Unknown relay",
        },
        WEBHOOK_SERVER_FIELDS,
      ),
    ).toEqual({
      errors: {
        url: "URL has no host",
        secret: "String should have at least 1 character",
        relays: "Unknown relay",
      },
      unmapped: [],
    });
  });

  it("keeps an error it cannot place, so it is still shown", () => {
    expect(mapServerErrors({ type: "Input should be 'webhook'" }, WEBHOOK_SERVER_FIELDS)).toEqual({
      errors: {},
      unmapped: ["type: Input should be 'webhook'"],
    });
  });
});
