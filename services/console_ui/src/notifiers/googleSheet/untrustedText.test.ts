import { describe, expect, it } from "vitest";

import { describeValue, showControlCharacters } from "./untrustedText";

describe("a value of a trade", () => {
  it.each([
    ["10", '"10"'],
    [10, "10"],
    [false, "false"],
    [null, "empty"],
    [undefined, "empty"],
    ["", '""'],
    [[], "[]"],
    ["<b>x</b>", '"<b>x</b>"'],
    ["a\u202eb", '"a\\u202eb"'],
  ])("%j is shown as %s", (value, text) => {
    expect(describeValue(value)).toBe(text);
  });

  it("is cut when it is long", () => {
    expect(describeValue("x".repeat(5000)).length).toBeLessThan(130);
  });
});

it("shows characters that are invisible or turn the text around", () => {
  expect(showControlCharacters("a\u200b\u2028\u0007b")).toBe("a\\u200b\\u2028\\u0007b");
});
