import { describe, expect, it } from "vitest";

import {
  findRelaysWithoutNotifier,
  describeRelaysWithoutNotifier,
  relaysLeftWithoutNotifier,
} from "./relaysWithoutNotifier";
import { destinationHost, scopeLabel, UNREADABLE_HOST } from "./format";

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

  it("shows only the host of a URL the browser cannot parse, which the backend accepts", () => {
    // A browser's `new URL()` rejects a "|", "^" or "<" in the host; the backend does not.
    expect(destinationHost("https://ho|st.example.com/in/secret-token")).toBe("ho|st.example.com");
    expect(destinationHost("https://user:pass@ho^st.example.com:8443/in?key=abc#frag")).toBe(
      "ho^st.example.com:8443",
    );
    expect(destinationHost("https://a<b\\in/secret-token")).toBe("a<b");
    expect(destinationHost("https://ho|st.example.com?key=abc")).toBe("ho|st.example.com");
  });

  it("never shows the user or password before the host, even with a backslash in them", () => {
    // The backend takes the host after the last "@", so these are sent to
    // hooks.example.com; a browser's `new URL()` reads the "\" as a "/".
    expect(destinationHost("https://user:s3cret\\@hooks.example.com/in")).toBe("hooks.example.com");
    expect(destinationHost("https://SECRET\\@hooks.example.com/in")).toBe("hooks.example.com");
    expect(destinationHost("https://user@pass\\word@hooks.example.com:8443/in")).toBe(
      "hooks.example.com:8443",
    );
  });

  it("shows the host the backend sends to", () => {
    expect(destinationHost("https://hooks.example.com\\@other.example.com/in")).toBe(
      "other.example.com",
    );
    // An "@" after the host belongs to the path, query or fragment.
    expect(destinationHost("https://hooks.example.com/in@other.example.com")).toBe(
      "hooks.example.com",
    );
    expect(destinationHost("https://hooks.example.com?key=a@other.example.com")).toBe(
      "hooks.example.com",
    );
    expect(destinationHost("https://user:pass@[::1]:8443/in")).toBe("[::1]:8443");
    expect(destinationHost("HTTPS://Hooks.Example.COM/in")).toBe("hooks.example.com");
  });

  it("shows a placeholder, never the URL, when no host can be read", () => {
    expect(destinationHost("not a url/secret-token")).toBe(UNREADABLE_HOST);
    expect(destinationHost("https://user:pass@/secret-token")).toBe(UNREADABLE_HOST);
  });

  it("labels a scope", () => {
    expect(scopeLabel(null)).toBe("All relays");
    expect(scopeLabel(["ibkr", "kraken"])).toBe("IBKR, Kraken");
  });
});
