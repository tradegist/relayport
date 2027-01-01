import { describe, expect, it } from "vitest";

import type { NotifierCodeError, SandboxCodePreviewResponse } from "../../api/types";
import { findLineOfLastError, listFailedLinesOfPreview } from "./failedLines";

const CODE = ["const toPrice = (trade) => {", "  return trade.a.b;", "};", "return [toPrice()];"];

function makeError(lines: number[], overrides: Partial<NotifierCodeError> = {}): NotifierCodeError {
  return {
    whatFailed: "The code failed for a trade",
    message: "TypeError",
    line: lines[0] ?? null,
    stack: lines.map((line) => ({ functionName: null, line })),
    codeLines: lines.map((line) => ({ line, text: CODE[line - 1] ?? "" })),
    at: "2026-06-01T11:00:00Z",
    ...overrides,
  };
}

describe("the line of the last error", () => {
  const error = makeError([2, 4]);
  const find = (...code: string[]) => findLineOfLastError(error, code.join("\n"));
  const [first = "", failed = "", third = "", last = ""] = CODE;

  it.each([
    ["is where it was while nothing changed", CODE, 2],
    ["stays when another line changed", ["const toPrice = (t) => {", failed, third, last], 2],
    ["moves with its text", ["// A note", "", ...CODE], 4],
    ["is not known once it changed", [first, "  return trade.a?.b;", third, last], null],
    ["is not known once its indentation changed", [first, `  ${failed}`, third, last], null],
    ["is not known once it was removed", [first, third, last], null],
    ["is not known once a call that led to it changed", [first, failed, third, "return [];"], null],
    ["is not known when it moved and its text is there twice", ["", ...CODE, failed], null],
    ["is where it was when its text is there again", [...CODE, failed], 2],
    ["is not known without any code", [""], null],
  ])("%s", (_, code, line) => {
    expect(find(...code)).toBe(line);
  });

  it("is found whatever ends the lines", () => {
    expect(findLineOfLastError(error, CODE.join("\r\n"))).toBe(2);
  });

  it("is not known when one of two lines with the same text is gone", () => {
    const twice = makeError([1, 3], {
      codeLines: [
        { line: 1, text: "call();" },
        { line: 3, text: "call();" },
      ],
    });
    expect(findLineOfLastError(twice, "call();\n\ncall();")).toBe(1);
    expect(findLineOfLastError(twice, "call();\n\nother();")).toBeNull();
  });

  it("is not known when its text was not saved, or the line itself is not known", () => {
    const code = CODE.join("\n");
    expect(findLineOfLastError(makeError([2], { codeLines: [] }), code)).toBeNull();
    expect(findLineOfLastError(makeError([4], { line: 2 }), code)).toBeNull();
    expect(findLineOfLastError(makeError([]), code)).toBeNull();
  });
});

describe("the failed lines of a preview", () => {
  const trade = {} as SandboxCodePreviewResponse["results"][number]["trade"];
  const failedOn = (line: number | null) => ({
    trade,
    cells: null,
    error: { message: "x", line },
  });

  it("are each named once, in order, and only when they are known", () => {
    expect(
      listFailedLinesOfPreview({
        error: null,
        leftOutTradeCount: 0,
        results: [
          failedOn(7),
          failedOn(2),
          failedOn(null),
          { trade, cells: [], error: null },
          failedOn(7),
        ],
      }),
    ).toEqual([2, 7]);
  });

  it("is the line of an error that stopped the whole run", () => {
    const response = { leftOutTradeCount: 0, results: [] };
    expect(listFailedLinesOfPreview({ ...response, error: { message: "x", line: 3 } })).toEqual([
      3,
    ]);
    expect(listFailedLinesOfPreview({ ...response, error: null })).toEqual([]);
  });
});
