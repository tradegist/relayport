import { describe, expect, it } from "vitest";

import { makeNotifier } from "../test/fakeApi";
import type { NotifierFormValues } from "./form";
import {
  emptyFormValues,
  formValuesFromNotifier,
  isEmptyPatch,
  mapServerErrors,
  toCreatePayload,
  toPatchPayload,
  validateForm,
} from "./form";

function filled(overrides: Partial<NotifierFormValues> = {}): NotifierFormValues {
  return {
    ...emptyFormValues(),
    name: "Prod hook",
    url: "https://example.com/webhook",
    secret: "signing-secret",
    ...overrides,
  };
}

describe("validateForm", () => {
  it("accepts a complete new notifier", () => {
    expect(validateForm(filled())).toEqual({});
  });

  it("requires a name, a URL and a signing secret", () => {
    expect(validateForm(emptyFormValues())).toEqual({
      name: "Give the notifier a name",
      url: "Enter the URL to send trades to",
      secret: "Enter the signing secret",
    });
  });

  it("rejects a URL that is not http(s)", () => {
    expect(validateForm(filled({ url: "ftp://example.com" })).url).toBe(
      "URL must start with http:// or https://",
    );
  });

  it("requires a relay when the scope is a selection", () => {
    expect(validateForm(filled({ scope: "selected", relays: [] })).relays).toBeDefined();
    expect(validateForm(filled({ scope: "selected", relays: ["ibkr"] }))).toEqual({});
  });

  it("does not ask again for a stored secret that is kept", () => {
    expect(validateForm(filled({ secretMode: "keep", secret: "" }))).toEqual({});
  });

  it("requires a header value when a header name is given", () => {
    expect(validateForm(filled({ headerName: "Authorization" })).headerValue).toBeDefined();
    expect(
      validateForm(filled({ headerName: "Authorization", headerValueMode: "clear" })).headerValue,
    ).toBeDefined();
    expect(validateForm(filled({ headerName: "Authorization", headerValueMode: "keep" }))).toEqual(
      {},
    );
  });
});

describe("toCreatePayload", () => {
  it("trims values and scopes to all relays by default", () => {
    expect(
      toCreatePayload(filled({ name: "  Prod hook ", url: " https://example.com/webhook " })),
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
    const payload = toCreatePayload(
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
    expect(toCreatePayload(filled({ headerValue: "orphan" })).secrets.headerValue).toBeNull();
  });
});

describe("toPatchPayload", () => {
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
  const untouched = formValuesFromNotifier(stored);

  it("is empty when nothing changed", () => {
    const patch = toPatchPayload(stored, untouched);

    expect(patch).toEqual({});
    expect(isEmptyPatch(patch)).toBe(true);
  });

  it("sends only the field that changed, and never an untouched secret", () => {
    expect(toPatchPayload(stored, { ...untouched, name: "Renamed" })).toEqual({
      name: "Renamed",
    });
  });

  it("sends a replaced signing secret", () => {
    expect(
      toPatchPayload(stored, {
        ...untouched,
        secretMode: "replace",
        secret: " new-secret ",
      }),
    ).toEqual({ secrets: { secret: "new-secret" } });
  });

  it("sends null to clear the header value", () => {
    expect(toPatchPayload(stored, { ...untouched, headerValueMode: "clear" })).toEqual({
      secrets: { headerValue: null },
    });
  });

  it("tells all relays (null) from a selection", () => {
    expect(
      toPatchPayload(stored, {
        ...untouched,
        scope: "selected",
        relays: ["ibkr"],
      }),
    ).toEqual({ relays: ["ibkr"] });

    const scoped = makeNotifier({ relays: ["ibkr"] });
    expect(
      toPatchPayload(scoped, {
        ...formValuesFromNotifier(scoped),
        scope: "all",
      }),
    ).toEqual({ relays: null });
  });

  it("does not report a reordered selection as a change", () => {
    const scoped = makeNotifier({ relays: ["ibkr", "kraken"] });

    expect(
      toPatchPayload(scoped, {
        ...formValuesFromNotifier(scoped),
        relays: ["kraken", "ibkr"],
      }),
    ).toEqual({});
  });

  it("sends settings whole, and leaves the header value to the server when the name is removed", () => {
    expect(toPatchPayload(stored, { ...untouched, headerName: "" })).toEqual({
      settings: { url: "https://example.com/webhook", headerName: null },
    });
  });
});

describe("mapServerErrors", () => {
  it("places server field paths on form fields", () => {
    expect(
      mapServerErrors({
        "settings.url": "URL has no host",
        "secrets.secret": "String should have at least 1 character",
        "relays.0": "Input should be 'ibkr' or 'kraken'",
      }),
    ).toEqual({
      errors: {
        url: "URL has no host",
        secret: "String should have at least 1 character",
        relays: "Input should be 'ibkr' or 'kraken'",
      },
      unmapped: [],
    });
  });

  it("keeps an error it cannot place, so it is still shown", () => {
    expect(mapServerErrors({ type: "Input should be 'webhook'" })).toEqual({
      errors: {},
      unmapped: ["type: Input should be 'webhook'"],
    });
  });
});
