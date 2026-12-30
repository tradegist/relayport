import type { Completion, CompletionResult } from "@codemirror/autocomplete";
import { CompletionContext } from "@codemirror/autocomplete";
import { EditorState } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { describe, expect, it } from "vitest";

import { makeContext } from "../../test/fakeApi";
import { completeContext } from "./contextCompletion";
import type { SeenContext } from "./contextPaths";

const SEEN: SeenContext[] = [
  {
    label: "IBKR · flex",
    context: makeContext({ raw: { accountId: "U", "Trade ID": 1, order: { id: 2 } } }),
  },
  {
    label: "Kraken · ws_execution (sample)",
    context: makeContext({ raw: { ordertype: "limit", accountId: "K" } }),
  },
];

/** The code without the one `|` that marks the cursor, and where it stood. */
function readCursor(code: string): { doc: string; position: number } {
  const [before, after, ...others] = code.split("|");
  if (before === undefined || after === undefined || others.length > 0) {
    throw new Error(`Mark the cursor with one "|" in: ${code}`);
  }
  return { doc: before + after, position: before.length };
}

/** What is suggested where `|` stands. */
function complete(code: string, { isAsked = false } = {}): CompletionResult | null {
  const { doc, position } = readCursor(code);
  const state = EditorState.create({ doc });
  return completeContext(() => SEEN)(new CompletionContext(state, position, isAsked));
}

function names(code: string): string[] {
  return complete(code)?.options.map((option) => option.label) ?? [];
}

function find(code: string, label: string): Completion {
  const option = complete(code)?.options.find((item) => item.label === label);
  if (option === undefined) throw new Error(`${label} is not suggested`);
  return option;
}

/** The code after the suggestion was chosen. */
function choose(code: string, label: string): string {
  const { doc, position } = readCursor(code);
  const view = new EditorView({ doc });
  const option = find(code, label);
  if (typeof option.apply !== "function") throw new Error("The suggestion has no code");
  option.apply(view, option, complete(code)?.from ?? position, position);
  const chosen = view.state.doc.toString();
  view.destroy();
  return chosen;
}

const WITH_NAMES = "const { trade, relay } = $context;\n";

describe("what the editor suggests", () => {
  it("is what $context holds", () => {
    expect(names("return [$context.|]")).toEqual(["trade", "relay"]);
    expect(names("return [$context.trade.|]")).toEqual(
      expect.arrayContaining(["symbol", "price", "raw"]),
    );
    expect(names("return [$context.relay.|]")).toEqual(["id", "broker"]);
    expect(names("return [$context.trade.option?.|]")).toContain("strike");
  });

  it("works with the names the code gives", () => {
    expect(names(`${WITH_NAMES}return [trade.|]`)).toContain("symbol");
    expect(names(`${WITH_NAMES}return [trade.pr|]`)).toContain("price");
    expect(names(`${WITH_NAMES}return [relay.|]`)).toEqual(["id", "broker"]);
    expect(names("const t = $context.trade;\nreturn [t.|]")).toContain("symbol");
  });

  it("works before the list is closed", () => {
    expect(names(`${WITH_NAMES}return [trade.|`)).toContain("symbol");
    expect(names(`${WITH_NAMES}return [trade.symbol, trade.|`)).toContain("symbol");
  });

  it("is, in raw, what was seen in trades, each with where", () => {
    expect(names("return [$context.trade.raw.|]")).toEqual([
      "accountId",
      "Trade ID",
      "order",
      "ordertype",
    ]);
    expect(find("return [$context.trade.raw.|]", "accountId").detail).toBe(
      "IBKR · flex, Kraken · ws_execution (sample)",
    );
    expect(names(`${WITH_NAMES}return [trade.raw.order.|]`)).toEqual(["id"]);
  });

  it("offers $context itself, and the names given to parts of it", () => {
    expect(names("return [$con|]")).toContain("$context");
    expect(names(`${WITH_NAMES}return [tr|]`)).toEqual(["$context", "trade", "relay"]);
  });

  it.each([
    ["in a text", 'return ["$context.|"]'],
    ["in a comment", "// $context.|"],
    ["at the start of a word in a text", `${WITH_NAMES}return ["tr|"]`],
    ["at the start of a word in a comment", `${WITH_NAMES}// tr|`],
    ["after something else", "const x = {};\nreturn [x.|]"],
    ["where nothing is typed", "return [|]"],
  ])("is nothing %s", (_where, code) => {
    expect(complete(code)).toBeNull();
  });

  it("can be asked for where nothing is typed", () => {
    expect(complete("return [|]", { isAsked: true })?.options.map((item) => item.label)).toEqual([
      "$context",
    ]);
  });

  it.each([
    ["return [$context.trade.sy|]", "symbol", "return [$context.trade.symbol]"],
    ["return [$context.trade.option.|]", "strike", "return [$context.trade.option?.strike]"],
    ["return [$context.trade.raw.|]", "Trade ID", 'return [$context.trade.raw["Trade ID"]]'],
    ["return [$context.trade.raw.order.|]", "id", "return [$context.trade.raw.order?.id]"],
  ])("becomes code that works: %s", (code, label, expected) => {
    expect(choose(code, label)).toBe(expected);
  });

  it("shows a long or a strange name of the broker as short, visible text", () => {
    const seen = [
      { label: "x", context: makeContext({ raw: { [`\u202e${"n".repeat(500)}`]: 1 } }) },
    ];
    const code = "return [$context.trade.raw.]";
    const result = completeContext(() => seen)(
      new CompletionContext(EditorState.create({ doc: code }), code.length - 1, false),
    );
    const label = result?.options[0]?.label ?? "";
    expect(label).toMatch(/^\\u202en+…$/);
    expect(label.length).toBeLessThan(100);
  });
});
