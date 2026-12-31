import { describe, expect, it } from "vitest";

import { isNameInUse } from "./form";

describe("a name that another notifier has", () => {
  const others = [
    { type: "webhook", name: "Prod hook" },
    { type: "google_sheet", name: "Journal" },
  ] as const;

  it("is in use for the same type only", () => {
    expect(isNameInUse("Prod hook", "webhook", others)).toBe(true);
    expect(isNameInUse("Prod hook", "google_sheet", others)).toBe(false);
    expect(isNameInUse("Journal", "google_sheet", others)).toBe(true);
  });

  it("is the same name whatever its capitals and the spaces around it", () => {
    expect(isNameInUse("  prod HOOK ", "webhook", others)).toBe(true);
    expect(isNameInUse("Prod  hook", "webhook", others)).toBe(false);
  });

  it("is free when no notifier has it", () => {
    expect(isNameInUse("Backup hook", "webhook", others)).toBe(false);
    expect(isNameInUse("Prod hook", "webhook", [])).toBe(false);
  });
});
