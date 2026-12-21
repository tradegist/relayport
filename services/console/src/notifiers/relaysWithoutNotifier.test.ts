import { describe, expect, it } from "vitest";

import {
  findRelaysWithoutNotifier,
  describeRelaysWithoutNotifier,
  relaysLeftWithoutNotifier,
} from "./relaysWithoutNotifier";
import { destinationHost, scopeLabel } from "./format";

const all = { enabled: true, relays: null };
const ibkrOnly = { enabled: true, relays: ["ibkr" as const] };
const paused = { enabled: false, relays: null };

describe("findRelaysWithoutNotifier", () => {
  it("is none when a notifier for all relays is enabled", () => {
    expect(findRelaysWithoutNotifier(["ibkr", "kraken"], [all])).toEqual({ kind: "none" });
  });

  it("is everything when no notifier is enabled", () => {
    expect(findRelaysWithoutNotifier(["ibkr"], [])).toEqual({ kind: "all" });
    expect(findRelaysWithoutNotifier(["ibkr"], [paused])).toEqual({ kind: "all" });
  });

  it("names the relays no enabled notifier covers", () => {
    expect(findRelaysWithoutNotifier(["ibkr", "kraken"], [ibkrOnly, paused])).toEqual({
      kind: "relays",
      relays: ["kraken"],
    });
  });
});

describe("relaysLeftWithoutNotifier", () => {
  it("reports the relays a change newly leaves without a notifier", () => {
    expect(relaysLeftWithoutNotifier(["ibkr", "kraken"], [all], [ibkrOnly])).toEqual({
      kind: "relays",
      relays: ["kraken"],
    });
  });

  it("reports removing the last enabled notifier", () => {
    expect(relaysLeftWithoutNotifier(["ibkr"], [all], [])).toEqual({ kind: "all" });
  });

  it("does not blame a change for a relay that already had no notifier", () => {
    expect(
      relaysLeftWithoutNotifier(["ibkr", "kraken"], [ibkrOnly], [ibkrOnly, paused]),
    ).toBeNull();
    expect(relaysLeftWithoutNotifier(["ibkr"], [paused], [])).toBeNull();
  });

  it("is null when the change leaves every relay covered", () => {
    expect(relaysLeftWithoutNotifier(["ibkr"], [all, ibkrOnly], [ibkrOnly])).toBeNull();
  });
});

describe("describeRelaysWithoutNotifier", () => {
  it("says that trades are marked processed and not sent later", () => {
    expect(describeRelaysWithoutNotifier({ kind: "all" })).toContain("will not be sent later");
    expect(describeRelaysWithoutNotifier({ kind: "relays", relays: ["ibkr", "kraken"] })).toMatch(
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
