import { describe, expect, it } from "vitest";

import { STARTING_CODE } from "../googleSheetValues";
import { findUnknownFields, parseCode } from "./contextReferences";

function findNames(code: string) {
  return findUnknownFields(parseCode(code), code).map(
    ({ name, owner, line }) => `${line} ${owner}: ${name}`,
  );
}

describe("a name that $context does not have", () => {
  it.each([
    ["return [$context.trad]", ["1 $context: trad"]],
    ["return [$context.trade.symbl]", ["1 the trade: symbl"]],
    ["return [$context.relay.name]", ["1 the relay: name"]],
    ["return [$context.trade.option?.strke]", ["1 the option: strke"]],
    ["const { trade } = $context;\nreturn [trade.simbol]", ["2 the trade: simbol"]],
    ["const { trade: t } = $context;\nreturn [t.simbol]", ["2 the trade: simbol"]],
    ["const t = $context.trade;\nreturn [t.simbol]", ["2 the trade: simbol"]],
    ["const { trades } = $context;\nreturn []", ["1 $context: trades"]],
    ["const { simbol } = $context.trade;\nreturn [simbol]", ["1 the trade: simbol"]],
    ["return [($context.trade).simbol]", ["1 the trade: simbol"]],
  ])("is found in %j", (code, expected) => {
    expect(findNames(code)).toEqual(expected);
  });

  it.each([
    ["the starting example", STARTING_CODE],
    ["raw, whatever its fields are", "return [$context.trade.raw.anything.at.all]"],
    ["what every object has", "return [$context.trade.toString()]"],
    ["methods of a value", "return [$context.trade.symbol.toUpperCase()]"],
    ["other objects", "const x = { a: 1 };\nreturn [x.b, Math.foo]"],
    ["a text", 'return ["$context.trade.simbol"]'],
    ["a comment", "// $context.trade.simbol\nreturn []"],
    ["a parameter of the same name", "const f = (trade) => trade.simbol;\nreturn []"],
    [
      "a name that is declared twice",
      "const { trade } = $context;\n{ const trade = { a: 1 }; trade.b }\nreturn []",
    ],
    ["code that refers to itself", "const a = b.trade; const b = a.trade;\nreturn [a.x]"],
    ["code that does not parse", "return [$context.trade."],
  ])("is not found in %s", (_what, code) => {
    expect(findNames(code)).toEqual([]);
  });

  it("is where it stands in the code", () => {
    const code = "return [$context.trade.simbol]";
    const [unknown] = findUnknownFields(parseCode(code), code);
    expect(code.slice(unknown?.from, unknown?.to)).toBe("simbol");
  });
});
