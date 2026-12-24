import { describe, expect, it } from "vitest";

import { relativeAge } from "./Freshness";

const NOW = Date.parse("2026-06-01T12:00:00Z");
const SECOND = 1000;
const MINUTE = 60 * SECOND;
const HOUR = 60 * MINUTE;

function ageOf(elapsedMs: number): string {
  return relativeAge(NOW - elapsedMs, NOW);
}

describe("relativeAge", () => {
  it("says just now for the first seconds", () => {
    expect(ageOf(4 * SECOND)).toBe("just now");
  });

  it("counts seconds under a minute", () => {
    expect(ageOf(8 * SECOND)).toBe("8s ago");
  });

  it("counts minutes under an hour", () => {
    expect(ageOf(3 * MINUTE)).toBe("3 min ago");
  });

  it("counts hours up to 47 h", () => {
    expect(ageOf(47 * HOUR)).toBe("47 h ago");
  });

  it("counts days from 48 h, always in the plural", () => {
    expect(ageOf(48 * HOUR)).toBe("2 days ago");
    expect(ageOf(5 * 24 * HOUR)).toBe("5 days ago");
  });
});
