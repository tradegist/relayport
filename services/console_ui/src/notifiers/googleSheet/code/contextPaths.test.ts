import { describe, expect, it } from "vitest";

import { makeContext } from "../../../test/fakeApi";
import { findSeenNames, fitIntoCode, listContextValues, toPathCode } from "./contextPaths";

describe("the code of a path", () => {
  it.each([
    [["trade", "symbol"], "$context.trade.symbol"],
    [["relay", "broker"], "$context.relay.broker"],
    // What can be missing is asked for with `?.`: a stock has no option.
    [["trade", "option", "strike"], "$context.trade.option?.strike"],
    [["trade", "execIds", 0], "$context.trade.execIds[0]"],
    [["trade", "raw", "accountId"], "$context.trade.raw.accountId"],
    [["trade", "raw", "order", "id"], "$context.trade.raw.order?.id"],
    [["trade", "raw", "legs", 0, "id"], "$context.trade.raw.legs?.[0]?.id"],
    [["trade", "raw", "Trade ID"], '$context.trade.raw["Trade ID"]'],
    [["trade", "raw", "1st"], '$context.trade.raw["1st"]'],
  ])("%j is %s", (path, code) => {
    expect(toPathCode(path)).toBe(code);
  });

  it("keeps a name of the broker a name, whatever is in it", () => {
    const name = '"]; fetch("https://evil.example.com"); ["\u2028\u202e';
    const code = toPathCode(["trade", "raw", name]);

    expect(code).not.toMatch(/[\u2028\u202e]/);
    const key = /^\$context\.trade\.raw\[(.*)\]$/s.exec(code)?.[1] ?? "";
    expect(JSON.parse(key)).toBe(name);
  });
});

describe("a path put into the code", () => {
  it.each([
    ["an empty list", "return [", "];", "P"],
    ["after a value", "return [trade.symbol", "];", ", P"],
    ["after a comma", "return [trade.symbol, ", "];", "P"],
    ["before a value", "return [", "trade.symbol];", "P, "],
    ["between two values", "[a", "b]", ", P, "],
    ["after the last of one value per line", "[\n  a,\n  b", "\n];", ",\n  P"],
    ["after the only one on its line", "[\n  a", "\n];", ",\n  P"],
    ["within one of these lines", "[\n  a", ",\n  b\n];", ", P"],
    ["after a list on one line", "if (x) {\n  return [a", "];\n}", ", P"],
    ["after return", "return ", ";", "P"],
    ["inside a calculation", "[trade.price * ", "]", "P"],
    ["in a template", "[`${", "}`]", "P"],
  ])("%s", (_where, before, after, expected) => {
    expect(fitIntoCode("P", before, after)).toBe(expected);
  });
});

describe("the values of a trade", () => {
  it("are every single value, those of raw included, in the order of the interface", () => {
    const context = makeContext({
      execIds: ["e1", "e2"],
      raw: { nested: { deep: 1 }, list: [{ a: true }], none: null, emptyList: [] },
    });
    const values = listContextValues(context).map(({ path, value }) => [path.join("."), value]);

    expect(values[0]).toEqual(["trade.symbol", "ACME"]);
    expect(values).toContainEqual(["trade.execIds.1", "e2"]);
    expect(values).toContainEqual(["trade.raw.nested.deep", 1]);
    expect(values).toContainEqual(["trade.raw.list.0.a", true]);
    expect(values).toContainEqual(["trade.raw.none", null]);
    expect(values).toContainEqual(["trade.raw.emptyList", []]);
    expect(values).toContainEqual(["relay.id", "ibkr"]);
  });

  it("name the fields of an option also for a trade without one", () => {
    const names = listContextValues(makeContext()).map(({ path }) => path.join("."));
    expect(names).toContain("trade.option.strike");
  });
});

describe("the names seen in raw", () => {
  const seen = [
    { label: "IBKR · flex", context: makeContext({ raw: { accountId: "U", fees: { tax: 1 } } }) },
    { label: "Kraken · ws", context: makeContext({ raw: { accountId: "K", pair: "X" } }) },
    { label: "Kraken · ws", context: makeContext({ raw: { pair: "Y" } }) },
  ];

  it("come with where each was seen, once", () => {
    expect([...findSeenNames(seen, ["trade", "raw"])]).toEqual([
      ["accountId", ["IBKR · flex", "Kraken · ws"]],
      ["fees", ["IBKR · flex"]],
      ["pair", ["Kraken · ws"]],
    ]);
    expect([...findSeenNames(seen, ["trade", "raw", "fees"]).keys()]).toEqual(["tax"]);
  });

  it("are never those of JavaScript itself", () => {
    expect(findSeenNames(seen, ["trade", "raw", "constructor"]).size).toBe(0);
    const context = makeContext({ raw: JSON.parse('{"__proto__": 1}') as Record<string, unknown> });
    expect([...findSeenNames([{ label: "x", context }], ["trade", "raw"]).keys()]).toEqual([
      "__proto__",
    ]);
  });
});
