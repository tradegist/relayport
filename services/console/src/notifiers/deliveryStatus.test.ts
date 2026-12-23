import { describe, expect, it } from "vitest";

import type { NotifierDeliverySummary } from "../api/types";
import { makeNotifier } from "../test/fakeApi";
import {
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

describe("findDeliveryStatus", () => {
  it("is healthy when the last delivery went through", () => {
    expect(findDeliveryStatus(notifier, { n1: summary() })).toEqual({
      kind: "healthy",
      lastAt: LAST_AT,
      notDeliveredLast24hCount: 0,
    });
  });

  it("is failing when the last delivery failed and is not retried", () => {
    const status = findDeliveryStatus(notifier, {
      n1: summary({ lastState: "failed", notDeliveredLast24hCount: 1 }),
    });
    expect(status).toEqual({ kind: "failing", lastAt: LAST_AT, notDeliveredLast24hCount: 1 });
  });

  it("is retrying while any delivery waits for a retry, whatever came last", () => {
    const status = findDeliveryStatus(notifier, {
      n1: summary({ lastState: "delivered", retryingCount: 2 }),
    });
    expect(status).toEqual({ kind: "retrying", retryingCount: 2, notDeliveredLast24hCount: 0 });
  });

  it("is retrying, never healthy, when the last delivery is retrying but the count missed it", () => {
    // The backend reads the count and the last state separately: a delivery
    // that starts retrying between the two reads shows up in the last state only.
    const status = findDeliveryStatus(notifier, {
      n1: summary({ lastState: "retrying", retryingCount: 0 }),
    });
    expect(status).toEqual({ kind: "retrying", retryingCount: 1, notDeliveredLast24hCount: 0 });
  });

  it("has no deliveries when the notifier has no summary", () => {
    expect(findDeliveryStatus(notifier, {})).toEqual({ kind: "noDeliveries" });
    expect(findDeliveryStatus(notifier, { other: summary() })).toEqual({ kind: "noDeliveries" });
  });

  it("has no deliveries when it only has skipped ones on record", () => {
    const status = findDeliveryStatus(notifier, {
      n1: summary({ lastState: null, lastAt: null }),
    });
    expect(status).toEqual({ kind: "noDeliveries" });
  });

  it("is paused when the notifier is off, whatever the records say", () => {
    const paused = makeNotifier({ id: "n1", enabled: false });
    expect(findDeliveryStatus(paused, { n1: summary({ retryingCount: 3 }) })).toEqual({
      kind: "paused",
    });
    expect(findDeliveryStatus(paused, null)).toEqual({ kind: "paused" });
  });

  it("is unknown, not 'no deliveries', when the records could not be read", () => {
    expect(findDeliveryStatus(notifier, null)).toEqual({ kind: "unknown" });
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
    const healthy = findDeliveryStatus(notifier, { n1: summary() });
    expect(describeDeliveryStatus(healthy, "3 min ago")).toBe("Last delivered 3 min ago");
    const failing = findDeliveryStatus(notifier, { n1: summary({ lastState: "failed" }) });
    expect(describeDeliveryStatus(failing, "2 h ago")).toBe("Last delivery failed 2 h ago");
  });

  it("counts the deliveries waiting for a retry", () => {
    const one = findDeliveryStatus(notifier, { n1: summary({ retryingCount: 1 }) });
    expect(describeDeliveryStatus(one, "")).toBe("1 delivery waiting for a retry");
    const three = findDeliveryStatus(notifier, { n1: summary({ retryingCount: 3 }) });
    expect(describeDeliveryStatus(three, "")).toBe("3 deliveries waiting for a retry");
  });

  it("tells a paused notifier's operator that nothing is queued", () => {
    expect(describeDeliveryStatus({ kind: "paused" }, "")).toMatch(/not sent later/);
  });
});

describe("describeNotDelivered", () => {
  it("is silent when nothing failed", () => {
    expect(describeNotDelivered(findDeliveryStatus(notifier, { n1: summary() }))).toBeNull();
    expect(describeNotDelivered({ kind: "paused" })).toBeNull();
  });

  it("reports lost deliveries behind a healthy last one", () => {
    const status = findDeliveryStatus(notifier, { n1: summary({ notDeliveredLast24hCount: 2 }) });
    expect(describeNotDelivered(status)).toBe("2 failed deliveries in the last 24 h");
  });

  it("reports them next to a failing or retrying notifier too", () => {
    const failing = findDeliveryStatus(notifier, {
      n1: summary({ lastState: "failed", notDeliveredLast24hCount: 1 }),
    });
    expect(describeNotDelivered(failing)).toBe("1 failed delivery in the last 24 h");
    const retrying = findDeliveryStatus(notifier, {
      n1: summary({ retryingCount: 1, notDeliveredLast24hCount: 3 }),
    });
    expect(describeNotDelivered(retrying)).toBe("3 failed deliveries in the last 24 h");
  });

  it("is silent for a failure the relay is going to send again", () => {
    // Every notifier failed: the fills are unmarked and nothing is lost yet.
    const failing = findDeliveryStatus(notifier, {
      n1: summary({ lastState: "failed", notDeliveredLast24hCount: 0 }),
    });
    expect(failing.kind).toBe("failing");
    expect(describeNotDelivered(failing)).toBeNull();
  });
});
