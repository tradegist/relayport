import { describe, expect, it } from "vitest";

import type { Notifier, NotifierDeliverySummary, NotifierListResponse } from "../api/types";
import { makeGoogleSheetNotifier, makeNotifier } from "../test/fakeApi";
import { makeGoogleAccount } from "../test/fakeGoogle";
import {
  type DeliveryStatus,
  deliveryStatusLabel,
  describeDeliveryStatus,
  describeNotDelivered,
  findDeliveryStatus,
} from "./deliveryStatus";

const LAST_AT = "2026-06-01T12:00:00Z";

function summary(overrides: Partial<NotifierDeliverySummary> = {}): NotifierDeliverySummary {
  return {
    lastState: "delivered",
    lastAt: LAST_AT,
    retryingCount: 0,
    notDeliveredLast24hCount: 0,
    ...overrides,
  };
}

const notifier = makeNotifier({ id: "n1" });

/** The status of a notifier whose Google accounts are not known. */
function findStatus(
  ofNotifier: Notifier,
  deliverySummaries: NotifierListResponse["deliverySummaries"],
): DeliveryStatus {
  return findDeliveryStatus(ofNotifier, deliverySummaries, null);
}

describe("findDeliveryStatus", () => {
  it("is healthy when the last delivery went through", () => {
    expect(findStatus(notifier, { n1: summary() })).toEqual({
      kind: "healthy",
      lastAt: LAST_AT,
      notDeliveredLast24hCount: 0,
    });
  });

  it("is failing when the last delivery failed and is not retried", () => {
    const status = findStatus(notifier, {
      n1: summary({ lastState: "failed", notDeliveredLast24hCount: 1 }),
    });
    expect(status).toEqual({ kind: "failing", lastAt: LAST_AT, notDeliveredLast24hCount: 1 });
  });

  it("is retrying while any delivery waits for a retry, whatever came last", () => {
    const status = findStatus(notifier, {
      n1: summary({ lastState: "delivered", retryingCount: 2 }),
    });
    expect(status).toEqual({ kind: "retrying", retryingCount: 2, notDeliveredLast24hCount: 0 });
  });

  it("is retrying, never healthy, when the last delivery is retrying but the count missed it", () => {
    // The backend reads the count and the last state separately: a delivery
    // that starts retrying between the two reads shows up in the last state only.
    const status = findStatus(notifier, {
      n1: summary({ lastState: "retrying", retryingCount: 0 }),
    });
    expect(status).toEqual({ kind: "retrying", retryingCount: 1, notDeliveredLast24hCount: 0 });
  });

  it("has no deliveries when the notifier has no summary", () => {
    expect(findStatus(notifier, {})).toEqual({ kind: "noDeliveries" });
    expect(findStatus(notifier, { other: summary() })).toEqual({ kind: "noDeliveries" });
  });

  it("has no deliveries when it only has skipped ones on record", () => {
    const status = findStatus(notifier, {
      n1: summary({ lastState: null, lastAt: null }),
    });
    expect(status).toEqual({ kind: "noDeliveries" });
  });

  it("is paused when the notifier is off, whatever the records say", () => {
    const paused = makeNotifier({ id: "n1", enabled: false });
    expect(findStatus(paused, { n1: summary({ retryingCount: 3 }) })).toEqual({
      kind: "paused",
    });
    expect(findStatus(paused, null)).toEqual({ kind: "paused" });
  });

  it("tells a pause by RelayPort from one by hand", () => {
    const pause = { at: LAST_AT, afterDays: 7 };
    const sheet = makeGoogleSheetNotifier({ enabled: false, pausedByRelayPort: pause });
    const status = findDeliveryStatus(sheet, null, []);
    expect(status).toEqual({ kind: "pausedByRelayPort", pause });
    expect(deliveryStatusLabel(status.kind)).toBe("Paused");
    expect(describeDeliveryStatus(status, "")).toBe(
      "RelayPort paused it on 1 Jun: no trade could be written for 7 days",
    );
    expect(findStatus({ ...sheet, pausedByRelayPort: null }, null)).toEqual({ kind: "paused" });
  });

  it("is unknown, not 'no deliveries', when the records could not be read", () => {
    expect(findStatus(notifier, null)).toEqual({ kind: "unknown" });
  });
});

describe("the status of a Google Sheet notifier that was turned on after its last failure", () => {
  const sheet = makeGoogleSheetNotifier({ id: "n1", turnedOnAt: "2026-06-01T12:00:01Z" });
  const failed = { n1: summary({ lastState: "failed", notDeliveredLast24hCount: 1 }) };

  it("is not failing any more, and still counts what was lost", () => {
    const status = findStatus(sheet, failed);
    expect(status).toEqual({ kind: "noDeliveriesSinceTurnedOn", notDeliveredLast24hCount: 1 });
    expect(deliveryStatusLabel(status.kind)).toBe("No deliveries yet");
    expect(describeDeliveryStatus(status, "")).toBe("No delivery since it was turned on");
    expect(describeNotDelivered(status)).toBe("1 lost delivery in the last 24 h");
  });

  it("is failing for a failure since then, or when that time is not known", () => {
    for (const turnedOnAt of [LAST_AT, "2026-05-31T12:00:00Z", null]) {
      expect(findStatus({ ...sheet, turnedOnAt }, failed).kind).toBe("failing");
    }
  });

  it("is waiting while its trades wait for a limit", () => {
    const limitWait = { limit: "writes_per_minute", until: LAST_AT } as const;
    expect(findStatus({ ...sheet, limitWait, waitingTradeCount: 2 }, failed).kind).toBe("waiting");
  });

  it("keeps what went through, and what waits for a retry", () => {
    expect(findStatus(sheet, { n1: summary() }).kind).toBe("healthy");
    const retrying = { n1: summary({ lastState: "retrying", retryingCount: 1 }) };
    expect(findStatus(sheet, retrying).kind).toBe("retrying");
  });
});

describe("the status of a notifier that writes with a Google account", () => {
  const sheet = makeGoogleSheetNotifier({ id: "n1" });
  const account = makeGoogleAccount({ id: sheet.settings.connectionId });
  const delivered = { n1: summary() };

  it("comes from its deliveries while the account works", () => {
    expect(findDeliveryStatus(sheet, delivered, [account]).kind).toBe("healthy");
  });

  it("is 'not connected' once its account is disconnected, whatever was delivered", () => {
    const others = [makeGoogleAccount({ id: "another-connection" })];
    for (const accounts of [[], others]) {
      expect(findDeliveryStatus(sheet, delivered, accounts)).toEqual({
        kind: "accountNotConnected",
        notDeliveredLast24hCount: 0,
      });
      for (const nothingKnown of [null, {}]) {
        expect(findDeliveryStatus(sheet, nothingKnown, accounts)).toEqual({
          kind: "accountNotConnected",
          notDeliveredLast24hCount: 0,
        });
      }
    }
  });

  it("is 'access ended' when Google ended the access of its account", () => {
    const ended = [{ ...account, endedAt: "2026-05-01T00:00:00Z" }];
    expect(findDeliveryStatus(sheet, delivered, ended)).toEqual({
      kind: "accountAccessEnded",
      notDeliveredLast24hCount: 0,
    });
  });

  it("still counts the lost deliveries while the account cannot be used", () => {
    const losing = { n1: summary({ lastState: "failed", notDeliveredLast24hCount: 2 }) };
    const ended = { ...account, endedAt: "2026-05-01T00:00:00Z" };
    for (const accounts of [[], [ended]]) {
      expect(describeNotDelivered(findDeliveryStatus(sheet, losing, accounts))).toBe(
        "2 lost deliveries in the last 24 h",
      );
    }
  });

  it("claims nothing about the account while the accounts are not known", () => {
    expect(findDeliveryStatus(sheet, delivered, null).kind).toBe("healthy");
  });

  it("is paused first", () => {
    const paused = { ...sheet, enabled: false };
    expect(findDeliveryStatus(paused, delivered, [])).toEqual({ kind: "paused" });
  });

  it("does not concern a notifier that writes with no account", () => {
    expect(findDeliveryStatus(notifier, delivered, []).kind).toBe("healthy");
  });

  it("says what to do", () => {
    expect(deliveryStatusLabel("accountNotConnected")).toBe("Not connected");
    const notConnected = findDeliveryStatus(sheet, delivered, []);
    expect(describeDeliveryStatus(notConnected, "")).toBe(
      "Its Google account was disconnected. Choose the Google Sheet again",
    );
    expect(deliveryStatusLabel("accountAccessEnded")).toBe("Access ended");
    const ended = [{ ...account, endedAt: "2026-05-01T00:00:00Z" }];
    expect(describeDeliveryStatus(findDeliveryStatus(sheet, delivered, ended), "")).toBe(
      "Google ended the access of its account. Reconnect it under Google accounts",
    );
    expect(describeNotDelivered(notConnected)).toBeNull();
  });
});

describe("delivery status wording", () => {
  it("names each status", () => {
    expect(deliveryStatusLabel("healthy")).toBe("Healthy");
    expect(deliveryStatusLabel("failing")).toBe("Failing");
    expect(deliveryStatusLabel("retrying")).toBe("Retrying");
    expect(deliveryStatusLabel("noDeliveries")).toBe("No deliveries yet");
    expect(deliveryStatusLabel("paused")).toBe("Paused");
    expect(deliveryStatusLabel("unknown")).toBe("Unknown");
  });

  it("says when the last delivery happened", () => {
    const healthy = findStatus(notifier, { n1: summary() });
    expect(describeDeliveryStatus(healthy, "3 min ago")).toBe("Last delivered 3 min ago");
    const failing = findStatus(notifier, { n1: summary({ lastState: "failed" }) });
    expect(describeDeliveryStatus(failing, "2 h ago")).toBe("Last delivery failed 2 h ago");
  });

  it("counts the deliveries waiting for a retry", () => {
    const one = findStatus(notifier, { n1: summary({ retryingCount: 1 }) });
    expect(describeDeliveryStatus(one, "")).toBe("1 delivery waiting for a retry");
    const three = findStatus(notifier, { n1: summary({ retryingCount: 3 }) });
    expect(describeDeliveryStatus(three, "")).toBe("3 deliveries waiting for a retry");
  });

  it("tells a paused notifier's operator that nothing is queued", () => {
    expect(describeDeliveryStatus({ kind: "paused" }, "")).toMatch(/not sent later/);
  });
});

describe("describeNotDelivered", () => {
  it("is silent when nothing failed", () => {
    expect(describeNotDelivered(findStatus(notifier, { n1: summary() }))).toBeNull();
    expect(describeNotDelivered({ kind: "paused" })).toBeNull();
  });

  it("reports lost deliveries behind a healthy last one", () => {
    const status = findStatus(notifier, { n1: summary({ notDeliveredLast24hCount: 2 }) });
    expect(describeNotDelivered(status)).toBe("2 lost deliveries in the last 24 h");
  });

  it("reports them next to a failing or retrying notifier too", () => {
    const failing = findStatus(notifier, {
      n1: summary({ lastState: "failed", notDeliveredLast24hCount: 1 }),
    });
    expect(describeNotDelivered(failing)).toBe("1 lost delivery in the last 24 h");
    const retrying = findStatus(notifier, {
      n1: summary({ retryingCount: 1, notDeliveredLast24hCount: 3 }),
    });
    expect(describeNotDelivered(retrying)).toBe("3 lost deliveries in the last 24 h");
  });

  it("is silent for a failure the relay is going to send again", () => {
    // Every notifier failed: the fills are unmarked and nothing is lost yet.
    const failing = findStatus(notifier, {
      n1: summary({ lastState: "failed", notDeliveredLast24hCount: 0 }),
    });
    expect(failing.kind).toBe("failing");
    expect(describeNotDelivered(failing)).toBeNull();
  });
});

describe("trades that wait for a limit", () => {
  const limitWait = { limit: "writes_per_minute", until: LAST_AT } as const;
  const waiting = makeGoogleSheetNotifier({ limitWait, waitingTradeCount: 40 });

  it.each([
    ["delivered", { s1: summary() }],
    ["nothing", {}],
    ["skipped ones only", { s1: summary({ lastState: null, lastAt: null }) }],
  ])("are waiting after %s", (_name, summaries) => {
    const status = findStatus(waiting, summaries);
    expect(status.kind).toBe("waiting");
    expect(deliveryStatusLabel(status.kind)).toBe("Waiting");
    expect(describeDeliveryStatus(status, "")).toBe(
      "40 trades wait. Too many rows were sent in the last minute.",
    );
  });

  it("do not hide a failure, a pause or an unknown state", () => {
    expect(findStatus(waiting, { s1: summary({ lastState: "failed" }) }).kind).toBe("failing");
    expect(findStatus(waiting, { s1: summary({ lastState: "retrying" }) }).kind).toBe("retrying");
    expect(findStatus(waiting, { s1: summary({ retryingCount: 1 }) }).kind).toBe("retrying");
    expect(findStatus({ ...waiting, enabled: false }, { s1: summary() }).kind).toBe("paused");
    expect(findStatus(waiting, null).kind).toBe("unknown");
  });

  it("still count the deliveries that were lost", () => {
    const status = findStatus(waiting, { s1: summary({ notDeliveredLast24hCount: 2 }) });
    expect(describeNotDelivered(status)).toBe("2 lost deliveries in the last 24 h");
  });
});
