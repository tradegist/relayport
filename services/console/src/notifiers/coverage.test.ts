import { describe, expect, it } from "vitest";

import { deliveryGap, describeGap, gapOpenedBy } from "./coverage";
import { destinationHost, scopeLabel } from "./format";

const all = { enabled: true, relays: null };
const ibkrOnly = { enabled: true, relays: ["ibkr" as const] };
const paused = { enabled: false, relays: null };

describe("deliveryGap", () => {
  it("is none when a notifier for all relays is enabled", () => {
    expect(deliveryGap(["ibkr", "kraken"], [all])).toEqual({ kind: "none" });
  });

  it("is everything when no notifier is enabled", () => {
    expect(deliveryGap(["ibkr"], [])).toEqual({ kind: "all" });
    expect(deliveryGap(["ibkr"], [paused])).toEqual({ kind: "all" });
  });

  it("names the relays no enabled notifier covers", () => {
    expect(deliveryGap(["ibkr", "kraken"], [ibkrOnly, paused])).toEqual({
      kind: "relays",
      relays: ["kraken"],
    });
  });
});

describe("gapOpenedBy", () => {
  it("reports the relays a change newly leaves uncovered", () => {
    expect(gapOpenedBy(["ibkr", "kraken"], [all], [ibkrOnly])).toEqual({
      kind: "relays",
      relays: ["kraken"],
    });
  });

  it("reports removing the last enabled notifier", () => {
    expect(gapOpenedBy(["ibkr"], [all], [])).toEqual({ kind: "all" });
  });

  it("does not blame a change for a gap that already exists", () => {
    expect(gapOpenedBy(["ibkr", "kraken"], [ibkrOnly], [ibkrOnly, paused])).toBeNull();
    expect(gapOpenedBy(["ibkr"], [paused], [])).toBeNull();
  });

  it("is null when the change leaves every relay covered", () => {
    expect(gapOpenedBy(["ibkr"], [all, ibkrOnly], [ibkrOnly])).toBeNull();
  });
});

describe("describeGap", () => {
  it("says that trades are marked processed and not sent later", () => {
    expect(describeGap({ kind: "all" })).toContain("will not be sent later");
    expect(describeGap({ kind: "relays", relays: ["ibkr", "kraken"] })).toMatch(
      /^IBKR, Kraken have no enabled notifier/,
    );
  });
});

describe("format", () => {
  it("shows only the host of a destination, never its path or query", () => {
    expect(destinationHost("https://hooks.example.com:8443/in/secret-token?key=abc")).toBe(
      "hooks.example.com:8443",
    );
  });

  it("labels a scope", () => {
    expect(scopeLabel(null)).toBe("All relays");
    expect(scopeLabel(["ibkr", "kraken"])).toBe("IBKR, Kraken");
  });
});
