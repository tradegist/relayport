import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { describeSyntaxError, parseResult } from "./engine.ts";
import { MAX_FUNCTION_NAME_CHARACTERS, MAX_STACK_FRAMES } from "./limits.ts";
import type { CodeError, RunKind, RunReply, TradeResult } from "./protocol.ts";
import { runUserCode } from "./run.ts";

const CONTEXT = {
  trade: { symbol: "AAPL", volume: -3, price: 10.5, raw: { note: "a\0b", "@x": null } },
  relay: { id: "my-relay", broker: "ibkr" },
};

/** Code that closes the function it is put in, so that `statement` runs when the code is evaluated. */
function closeFunctionThenRun(statement: string): string {
  return `}); ${statement}; (function () {`;
}

async function run(
  code: string,
  contexts: Record<string, unknown>[] = [CONTEXT],
  kind: RunKind = "preview",
): Promise<RunReply> {
  return runUserCode({ kind, code, contexts });
}

async function runOne(code: string): Promise<TradeResult> {
  const reply = await run(code);
  assert.ok("results" in reply, JSON.stringify(reply));
  assert.equal(reply.results.length, 1);
  return reply.results[0] as TradeResult;
}

async function cellsOf(code: string): Promise<unknown> {
  const result = await runOne(code);
  assert.ok("cells" in result, JSON.stringify(result));
  return result.cells;
}

async function errorOf(code: string): Promise<CodeError> {
  const result = await runOne(code);
  assert.ok("error" in result, JSON.stringify(result));
  return result.error;
}

describe("the user's code", () => {
  it("reads $context and returns the cells", async () => {
    const code = `
      const { trade, relay } = $context;
      return [trade.symbol.toLowerCase(), $context.trade.volume, relay.broker, null, undefined]`;
    assert.deepEqual(await cellsOf(code), ["aapl", -3, "ibkr", null, null]);
  });
  it("is given one name only, so every other one is free for its own variables", async () => {
    const own = Object.keys({ ...CONTEXT, ...CONTEXT.trade, ...CONTEXT.relay });
    const declarations = own.map((name) => `const ${name} = typeof globalThis.${name};`).join("");
    assert.deepEqual(
      await cellsOf(`${declarations} return [${own.join()}]`),
      own.map(() => "undefined"),
    );
  });
  it("can end with a comment", async () => {
    assert.deepEqual(await cellsOf("return [1] // done"), [1]);
  });
  it("gets text with a NUL character whole, and can return it", async () => {
    assert.deepEqual(
      await cellsOf("const { raw } = $context.trade; return [raw.note, raw.note.length]"),
      ["a\0b", 3],
    );
  });
  it("runs once per trade, in order", async () => {
    const reply = await run("return [$context.n]", [{ n: 1 }, { n: 2 }]);
    assert.deepEqual(reply, { results: [{ cells: [1] }, { cells: [2] }] });
  });
  it("returns half of a surrogate pair as a replacement character", async () => {
    assert.deepEqual(await cellsOf('return ["😀".slice(0, 1)]'), ["\ufffd"]);
  });
});

describe("code that fails", () => {
  it("names the line of an error as the user sees it", async () => {
    const error = await errorOf("const a = 1\nconst b = null\nreturn [b.c]");
    assert.match(error.message, /^TypeError: /);
    assert.equal(error.line, 3);
  });
  it("names the line of a syntax error, for the whole run", async () => {
    const reply = await run("const a = 1\nreturn [a,,\nconst");
    assert.ok("error" in reply);
    assert.equal(reply.error.code, "syntax_error");
    assert.equal(reply.error.line, 3);
  });
  it("is only parsed without a trade", async () => {
    assert.deepEqual(await run("throw new Error('ran')", []), { results: [] });
    const reply = await run("return [", []);
    assert.ok("error" in reply && reply.error.code === "syntax_error");
  });
  it("does not run without a trade, even outside the function it is put in", async () => {
    for (const statement of ["throw new Error('ran')", "while (true)"]) {
      assert.deepEqual(await run(closeFunctionThenRun(statement), []), { results: [] });
    }
  });
  it("fails the trade when it throws outside the function it is put in", async () => {
    const code = `return [1]\n${closeFunctionThenRun("const a = null;\na.b")}`;
    assert.deepEqual(await errorOf(code), {
      message: "TypeError: cannot read property 'b' of null",
      line: 3,
      stack: [{ functionName: null, line: 3 }],
    });
    assert.equal(
      (await errorOf(closeFunctionThenRun("throw 'no price'"))).message,
      "The code threw no price",
    );
  });
  it("lists the calls that led to the error, the innermost one first", async () => {
    const code = [
      "const toPrice = (trade) => trade.missing.price;",
      "class Row {",
      "  cells() { return [1].map(() => toPrice($context.trade)); }",
      "}",
      "return new Row().cells();",
    ].join("\n");
    assert.deepEqual(await errorOf(code), {
      message: "TypeError: cannot read property 'price' of undefined",
      line: 1,
      stack: [
        { functionName: "toPrice", line: 1 },
        // A function without a name. Array.map itself is the engine's, and is left out.
        { functionName: null, line: 3 },
        { functionName: "cells", line: 3 },
        // The code itself.
        { functionName: null, line: 5 },
      ],
    });
  });
  it("lists a limited number of calls, with names of a limited length", async () => {
    const name = "f".repeat(MAX_FUNCTION_NAME_CHARACTERS + 50);
    const { stack } = await errorOf(
      `function ${name}(n) { if (n === 0) throw new Error("no"); return ${name}(n - 1) + 1; }\nreturn [${name}(50)]`,
    );
    assert.ok(stack.length > 1 && stack.length <= MAX_STACK_FRAMES, String(stack.length));
    assert.equal(stack[0]?.functionName, "f".repeat(MAX_FUNCTION_NAME_CHARACTERS));
    const short = await errorOf(
      "function f(n) { if (n === 0) throw new Error('no'); return f(n - 1) + 1; }\nreturn [f(50)]",
    );
    assert.equal(short.stack.length, MAX_STACK_FRAMES);
  });
  it("never cuts a name within a character: the relay would refuse the whole reply", async () => {
    const start = "f".repeat(MAX_FUNCTION_NAME_CHARACTERS - 1);
    const line = `    at ${start}\u{1F600} (userCode.js:3:1)`;
    const code = `const e = new Error("no"); e.stack = ${JSON.stringify(line)}; throw e;`;
    assert.equal((await errorOf(code)).stack[0]?.functionName, `${start}\uFFFD`);
  });
  it("knows no calls for what is not an error", async () => {
    for (const code of ["throw 'no price'", "return 1", "while (true);"]) {
      assert.deepEqual((await errorOf(code)).stack, [], code);
    }
  });
  it("takes no more from a stack that the code wrote than from a real one", async () => {
    const lines = [
      "    at forged (userCode.js:999999:1)",
      "    at x (insideEngine.js:3:1)",
      "    at y (/etc/passwd:1:1)",
      "secret text",
      "    at <b>bold</b> (userCode.js:0:1)",
    ];
    const code = `const e = new Error("no"); e.stack = ${JSON.stringify(lines.join("\n"))};\nthrow e;`;
    assert.deepEqual((await errorOf(code)).stack, [
      { functionName: "forged", line: 2 },
      { functionName: null, line: 1 },
    ]);
    assert.deepEqual((await errorOf("throw { message: 'no', stack: { a: 1 } }")).stack, []);
  });
  it("stops a delivery at its first failed trade, not a preview", async () => {
    const code = "if ($context.n === 1) throw new Error('no'); return [$context.n]";
    const contexts = [{ n: 0 }, { n: 1 }, { n: 2 }];
    const counts = await Promise.all(
      (["delivery", "preview"] as const).map(async (kind) => {
        const reply = await run(code, contexts, kind);
        return "results" in reply ? reply.results.length : -1;
      }),
    );
    assert.deepEqual(counts, [2, 3]);
  });
  it("says what was thrown when it is not an error", async () => {
    assert.equal((await errorOf("throw 'no price'")).message, "The code threw no price");
    assert.match((await errorOf("throw {}")).message, /without a message/);
    assert.match((await errorOf("throw Symbol('x')")).message, /Symbol\(x\)/);
  });
  it("cuts a long error", async () => {
    assert.equal((await errorOf("throw new Error('x'.repeat(100000))")).message.length, 500);
    const thrownOutside = closeFunctionThenRun("throw { message: 'x'.repeat(100000) }");
    assert.equal((await errorOf(thrownOutside)).message.length, 500);
  });
  it("cuts a long syntax error", () => {
    const error = describeSyntaxError("x".repeat(100000), "    at userCode.js:3:1\n", "one\ntwo");
    assert.equal(error.message.length, 500);
    assert.equal(error.line, 2);
  });
});

describe("a result that is not a row", () => {
  const refused: [string, string, RegExp][] = [
    ["no array", "return $context.trade.symbol", /must return an array/],
    ["nothing", "", /must return an array/],
    ["an empty array", "return []", /empty array/],
    ["too many cells", "return Array(51).fill(1)", /51 cells/],
    ["billions of cells", "return Array(4e9)", /4000000000 cells/],
    ["a long cell", "return [1, 'x'.repeat(1001)]", /Cell 2 has 1001/],
    ["a long row", "return Array(6).fill('x'.repeat(1000))", /row has 6000/],
    ["NaN", "return [NaN]", /Cell 1 is NaN/],
    ["Infinity", "return [1 / 0]", /Cell 1 is Infinity/],
    ["an object", "return [{}]", /type object/],
    ["a nested array", "return [[1]]", /type object/],
    ["a date", "return [new Date()]", /type object/],
    ["a function", "return [() => 1]", /type function/],
    ["a BigInt", "return [1n]", /type bigint/],
    ["a symbol", "return [Symbol()]", /type symbol/],
  ];
  for (const [name, code, message] of refused) {
    it(`refuses ${name}`, async () => {
      assert.match((await errorOf(code)).message, message);
    });
  }
  it("accepts a row that is exactly at the limits", async () => {
    const cells = await cellsOf("return Array(50).fill('x'.repeat(100))");
    assert.equal((cells as string[]).join("").length, 5000);
    assert.equal(((await cellsOf("return ['x'.repeat(1000)]")) as string[]).length, 1);
  });
});

describe("dates", () => {
  it("are in UTC", async () => {
    assert.deepEqual(await cellsOf("return [new Date(2026, 0, 1).toISOString()]"), [
      "2026-01-01T00:00:00.000Z",
    ]);
  });
  for (const code of [
    "return [new Date().toLocaleString('en-US', { timeZone: 'America/New_York' })]",
    "return [new Date().toLocaleDateString(undefined, { timeZone: 'Asia/Tokyo' })]",
    "return [new Date().toLocaleTimeString([], { timeZone: 'Europe/Paris' })]",
  ]) {
    it(`refuse a time zone: ${code.slice(8, 50)}`, async () => {
      assert.match((await errorOf(code)).message, /Time zones are not available/);
    });
  }
});

describe("Intl", () => {
  it("is not defined, so a check for it answers", async () => {
    assert.deepEqual(
      await cellsOf("return [typeof Intl, typeof Intl !== 'undefined' ? 'Intl' : 'no Intl']"),
      ["undefined", "no Intl"],
    );
    assert.deepEqual(await cellsOf("return [globalThis.Intl?.NumberFormat ?? 'no Intl']"), [
      "no Intl",
    ]);
  });
  for (const code of [
    "const price = 1;\nreturn [new Intl.NumberFormat('en').format(price)]",
    "const date = new Date();\nreturn [new Intl.DateTimeFormat('en').format(date)]",
  ]) {
    it(`fails the trade with what to do, and the line: ${code.slice(code.indexOf("Intl"), -1)}`, async () => {
      const error = await errorOf(code);
      assert.equal(
        error.message,
        "ReferenceError: Intl is not available here. Format numbers and dates yourself: " +
          "toFixed() for numbers, toISOString() or the getUTC… methods for dates (dates are in UTC)",
      );
      assert.equal(error.line, 2);
    });
  }
  it("is the only missing name that gets that text", async () => {
    assert.equal(
      (await errorOf("return [Intl2]")).message,
      "ReferenceError: 'Intl2' is not defined",
    );
  });
});

describe("hostile code", () => {
  const tooSlow = /longer than 300 ms/;
  const outOfMemory = /out of memory/;
  const attacks: [string, string, RegExp][] = [
    ["an endless loop", "while (true);", tooSlow],
    [
      "an endless loop that catches everything",
      "while (true) { try { while (true); } finally { continue } }",
      tooSlow,
    ],
    ["a runaway regular expression", "return [/^(a+)+$/.test('a'.repeat(40) + 'b')]", tooSlow],
    [
      "a getter that never ends",
      "const row = [1]; Object.defineProperty(row, 0, { get() { while (true); } }); return row",
      tooSlow,
    ],
    ["a proxy that never ends", "return new Proxy([1], { get() { while (true); } })", tooSlow],
    ["an error whose message never ends", "throw { get message() { while (true); } }", tooSlow],
    [
      "an endless loop outside the function it is put in",
      closeFunctionThenRun("while (true)"),
      tooSlow,
    ],
    [
      "an error whose message never ends, thrown outside the function it is put in",
      closeFunctionThenRun("throw { get message() { while (true); } }"),
      tooSlow,
    ],
    [
      "an error that cannot be read, thrown outside the function it is put in",
      closeFunctionThenRun("throw { get message() { throw 1 } }"),
      /could not be read/,
    ],
    ["code that leaves something else than a function", "}); ({", /not a function/],
    [
      "1 MB strings without end",
      "const a = []; while (true) a.push('x'.repeat(1048576) + a.length)",
      outOfMemory,
    ],
    [
      "1 MB arrays without end",
      "const a = []; while (true) a.push(new Uint8Array(1048576).fill(1))",
      outOfMemory,
    ],
    [
      "small objects without end",
      // Fills the memory slowly: on a slow CPU, the time limit stops it first.
      "const a = []; while (true) a.push({ a: a.length })",
      /out of memory|longer than 300 ms/,
    ],
    ["endless recursion", "function f() { return f() + 1 } return [f()]", /stack overflow/],
    [
      "a getter that throws",
      "return new Proxy([1], { get() { throw new Error('mine') } })",
      /mine/,
    ],
    ["an error that cannot be read", "throw { get message() { throw 1 } }", /could not be read/],
    [
      "a length that is not a number",
      "return new Proxy([1], { get: () => ({ valueOf: () => 1 }) })",
      /empty array/,
    ],
  ];
  for (const [name, code, message] of attacks) {
    it(`stops ${name}`, async () => {
      assert.match((await errorOf(code)).message, message);
    });
  }

  it("cannot change how its result is read", async () => {
    const replaceBuiltIns = `
      JSON.stringify = () => '{"cells":["forged"]}'
      Array.isArray = () => true
      Number.isFinite = () => true
      Reflect.apply = () => "forged"
      String.prototype.slice = String.prototype.toWellFormed = () => "forged"
      String.prototype.toJSON = Object.prototype.toJSON = () => "forged"
      Object.defineProperty(Object.prototype, "0", { get: () => "forged", set() {} })
      globalThis.String = () => "forged"
    `;
    assert.deepEqual(await cellsOf(`${replaceBuiltIns} return ["mine", 1]`), ["mine", 1]);
    assert.match((await errorOf(`${replaceBuiltIns} return [NaN]`)).message, /Cell 1 is NaN/);
    assert.match((await errorOf(`${replaceBuiltIns} return "x"`)).message, /must return an array/);
  });

  it("leaves nothing for the next trade", async () => {
    const code = `
      const was = $context.trade.symbol
      const found = [typeof globalThis.left, [].left, ({}).left, Math.left].map(String)
      globalThis.left = Array.prototype.left = Object.prototype.left = Math.left = "left"
      $context.trade.symbol = "forged"
      JSON.parse = () => ({ trade: { symbol: "forged" } })
      return [found.join(), was]`;
    const reply = await run(code, [CONTEXT, CONTEXT, CONTEXT]);
    const clean = { cells: ["undefined,undefined,undefined,undefined", "AAPL"] };
    assert.deepEqual(reply, { results: [clean, clean, clean] });
  });

  it("sees nothing of the process around it", async () => {
    const names = [
      "process",
      "require",
      "module",
      "global",
      "Buffer",
      "fetch",
      "WebSocket",
      "XMLHttpRequest",
      "setTimeout",
      "setInterval",
      "setImmediate",
      "queueMicrotask",
      "console",
      "WebAssembly",
      "Worker",
      "Deno",
      "Bun",
      "std",
      "os",
      "bjson",
      "print",
      "load",
      "loadScript",
      "gc",
    ];
    const code = `return [${JSON.stringify(names)}.filter((name) => name in globalThis).join()]`;
    assert.deepEqual(await cellsOf(code), [""]);
  });

  it("cannot import a module", async () => {
    const reply = await run("import fs from 'node:fs'; return [1]");
    assert.ok("error" in reply && reply.error.code === "syntax_error");
    // The promise never settles: nothing runs the engine's jobs.
    assert.deepEqual(
      await cellsOf(
        "let seen = 'nothing'; import('node:fs').then(() => { seen = 'module' }, () => { seen = 'refused' }); return [seen]",
      ),
      ["nothing"],
    );
  });
});

describe("the text that comes out of the engine", () => {
  it("is checked again outside", () => {
    const forged = [
      { cells: [] },
      { cells: Array(51).fill(1) },
      { cells: ["x".repeat(1001)] },
      { cells: Array(6).fill("x".repeat(1000)) },
      { cells: [[1]] },
      { cells: [{}] },
      { cells: "text" },
      { error: 1 },
      [],
      null,
      1,
    ];
    for (const value of forged) {
      const result = parseResult(JSON.stringify(value), "");
      assert.ok("error" in result, JSON.stringify(value).slice(0, 60));
    }
  });
  it("cannot name a line that is not in the code", () => {
    const result = parseResult('{"error":"x","stack":"userCode.js:999999"}', "one\ntwo");
    assert.deepEqual(result, { error: { message: "x", line: 2, stack: [] } });
  });
});
