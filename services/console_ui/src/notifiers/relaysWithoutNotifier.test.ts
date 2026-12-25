import { describe, expect, it } from "vitest";

import {
  findRelaysWithoutNotifier,
  describeRelaysWithoutNotifier,
  summariseRelaysWithoutNotifier,
  relaysLeftWithoutNotifier,
} from "./relaysWithoutNotifier";
import type { SomeRelaysWithoutNotifier } from "./relaysWithoutNotifier";
import {
  destinationHost,
  listInSentence,
  relayLabel,
  relayLabelOfId,
  scopeLabel,
  UNREADABLE_HOST,
} from "./format";
import type { RelaySummary } from "../api/types";
import { envRelay } from "../test/fakeApi";

const ibkr = envRelay("ibkr");
const kraken = envRelay("kraken");
// A relay with an id and a name of its own, on a broker another relay uses too.
const secondIbkr: RelaySummary = { id: "3f9c2a7d", broker: "ibkr", name: "Second account" };

const all = { enabled: true, relays: null };
const ibkrOnly = { enabled: true, relays: ["ibkr"] };
const paused = { enabled: false, relays: null };

describe("findRelaysWithoutNotifier", () => {
  it("is none when a notifier for all relays is enabled", () => {
    expect(findRelaysWithoutNotifier([ibkr, kraken], [all])).toEqual({ kind: "none" });
  });

  it("is everything when no notifier is enabled", () => {
    expect(findRelaysWithoutNotifier([ibkr], [])).toEqual({ kind: "all" });
    expect(findRelaysWithoutNotifier([ibkr], [paused])).toEqual({ kind: "all" });
  });

  it("names the relays no enabled notifier covers", () => {
    expect(findRelaysWithoutNotifier([ibkr, kraken], [ibkrOnly, paused])).toEqual({
      kind: "relays",
      relays: [kraken],
    });
  });
});

describe("two relays on the same broker", () => {
  it("are told apart by id, not by broker", () => {
    // Scoped to the env relay "ibkr" only: the second IBKR relay is not covered.
    expect(findRelaysWithoutNotifier([ibkr, secondIbkr], [ibkrOnly])).toEqual({
      kind: "relays",
      relays: [secondIbkr],
    });
    expect(
      findRelaysWithoutNotifier([ibkr, secondIbkr], [{ enabled: true, relays: ["3f9c2a7d"] }]),
    ).toEqual({ kind: "relays", relays: [ibkr] });
  });

  it("are named by their own labels in the warning", () => {
    expect(
      summariseRelaysWithoutNotifier({ kind: "relays", relays: [ibkr, secondIbkr] }, "now"),
    ).toBe("Trades from IBKR and Second account are not being sent");
  });
});

describe("relaysLeftWithoutNotifier", () => {
  it("reports the relays a change newly leaves without a notifier", () => {
    expect(relaysLeftWithoutNotifier([ibkr, kraken], [all], [ibkrOnly])).toEqual({
      kind: "relays",
      relays: [kraken],
    });
  });

  it("reports removing the last enabled notifier", () => {
    expect(relaysLeftWithoutNotifier([ibkr], [all], [])).toEqual({ kind: "all" });
  });

  it("does not blame a change for a relay that already had no notifier", () => {
    expect(relaysLeftWithoutNotifier([ibkr, kraken], [ibkrOnly], [ibkrOnly, paused])).toBeNull();
    expect(relaysLeftWithoutNotifier([ibkr], [paused], [])).toBeNull();
  });

  it("is null when the change leaves every relay covered", () => {
    expect(relaysLeftWithoutNotifier([ibkr], [all, ibkrOnly], [ibkrOnly])).toBeNull();
  });
});

describe("describeRelaysWithoutNotifier", () => {
  const both: SomeRelaysWithoutNotifier = { kind: "relays", relays: [ibkr, kraken] };
  const one: SomeRelaysWithoutNotifier = { kind: "relays", relays: [kraken] };

  it("says that trades are marked processed and not sent later", () => {
    expect(describeRelaysWithoutNotifier({ kind: "all" }, "now")).toContain(
      "will not be sent later",
    );
    expect(describeRelaysWithoutNotifier(both, "now")).toBe(
      "IBKR and Kraken have no enabled notifier. Their trades are marked as processed " +
        "without being sent, and will not be sent later.",
    );
    expect(describeRelaysWithoutNotifier(one, "now")).toMatch(
      /^Kraken has no enabled notifier\. Its trades are /,
    );
  });

  it("uses the future tense for a change that is not made yet", () => {
    for (const moment of ["afterConfirming", "afterSaving"] as const) {
      expect(describeRelaysWithoutNotifier({ kind: "all" }, moment)).toMatch(
        /^No notifier will be left enabled\. Trades will still be received/,
      );
      expect(describeRelaysWithoutNotifier(one, moment)).toMatch(
        /^Kraken will have no enabled notifier\. Its trades will be marked/,
      );
      expect(describeRelaysWithoutNotifier(both, moment)).toMatch(
        /^IBKR and Kraken will have no enabled notifier\. Their trades will be marked/,
      );
    }
  });
});

describe("summariseRelaysWithoutNotifier", () => {
  const all: SomeRelaysWithoutNotifier = { kind: "all" };
  const one: SomeRelaysWithoutNotifier = { kind: "relays", relays: [kraken] };

  it("says which trades are not sent now", () => {
    expect(summariseRelaysWithoutNotifier(all, "now")).toBe("No trades are being sent");
    expect(summariseRelaysWithoutNotifier(one, "now")).toBe(
      "Trades from Kraken are not being sent",
    );
  });

  it("says which trades will stop once a dialog is confirmed", () => {
    expect(summariseRelaysWithoutNotifier(all, "afterConfirming")).toBe(
      "No more trades will be sent",
    );
    expect(summariseRelaysWithoutNotifier(one, "afterConfirming")).toBe(
      "Trades from Kraken will no longer be sent",
    );
  });

  it("names saving as the trigger in the form", () => {
    expect(summariseRelaysWithoutNotifier(all, "afterSaving")).toBe(
      "If you save, no more trades will be sent",
    );
    expect(summariseRelaysWithoutNotifier(one, "afterSaving")).toBe(
      "If you save, trades from Kraken will no longer be sent",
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
    expect(scopeLabel(null, [ibkr, kraken])).toBe("All relays");
    expect(scopeLabel(["ibkr", "kraken"], [ibkr, kraken])).toBe("IBKR, Kraken");
    expect(scopeLabel(["3f9c2a7d", "ibkr"], [ibkr, secondIbkr])).toBe("Second account, IBKR");
  });

  it("calls a relay by its name, or by its broker when it has no name of its own", () => {
    // Defined in env: the name is the id.
    expect(relayLabel(ibkr)).toBe("IBKR");
    expect(relayLabel(secondIbkr)).toBe("Second account");
  });

  it("labels a relay that no longer runs by its id, or its broker for an env relay", () => {
    expect(relayLabelOfId("kraken", [ibkr])).toBe("Kraken");
    expect(relayLabelOfId("3f9c2a7d", [ibkr])).toBe("3f9c2a7d");
  });

  it("joins labels as they read in a sentence", () => {
    expect(listInSentence([])).toBe("");
    expect(listInSentence(["IBKR"])).toBe("IBKR");
    expect(listInSentence(["IBKR", "Kraken"])).toBe("IBKR and Kraken");
    expect(listInSentence(["A", "B", "C"])).toBe("A, B and C");
  });
});
