import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { setTimeout } from "node:timers/promises";

import { answerRequest, runUserCode } from "./run.ts";

void it("gives back the memory of an engine before the next trade", async (t) => {
  let created = 0;
  let givenBack = 0;
  // Not a `WeakRef`: a new one keeps its object until the current job ends.
  const registry = new FinalizationRegistry(() => {
    givenBack += 1;
  });
  const { Memory } = WebAssembly;
  WebAssembly.Memory = class extends Memory {
    constructor(descriptor: WebAssembly.MemoryDescriptor) {
      super(descriptor);
      created += 1;
      registry.register(this, undefined);
    }
  };
  t.after(() => {
    WebAssembly.Memory = Memory;
  });

  const contexts = [1, 2, 3, 4, 5].map((n) => ({ n }));
  await runUserCode({ kind: "preview", code: "return [$context.n]", contexts });
  // The registry reports later what the collections during the run found.
  await setTimeout(20);

  assert.equal(created, 5);
  // The last engine may still be there, and on a busy machine the one before it:
  // an engine can be given back one collection later. Without a collection, none is.
  assert.ok(givenBack >= 3, `only ${givenBack} of 5 engine memories were given back`);
});

describe("a check", () => {
  it("parses the code and runs nothing", async () => {
    const line = 'check {"code":"return [1]","contexts":[]}';
    assert.deepEqual(await answerRequest(Buffer.from(line)), { results: [] });
  });

  it("says why code cannot be read", async () => {
    const reply = await answerRequest(Buffer.from('check {"code":"return [","contexts":[]}'));
    assert.ok("error" in reply);
    assert.equal(reply.error.code, "syntax_error");
  });

  it("is refused with a trade: it has its turn before the previews", async () => {
    const reply = await answerRequest(Buffer.from('check {"code":"return [1]","contexts":[{}]}'));
    assert.ok("error" in reply);
    assert.equal(reply.error.code, "invalid_request");
    assert.match(reply.error.message, /no contexts/);
  });
});

describe("a request that is not valid", () => {
  const request = (fields: object): string =>
    `delivery ${JSON.stringify({ code: "return [1]", contexts: [], ...fields })}`;
  for (const [name, text, message] of [
    ["text that is not JSON", "delivery nonsense", /not JSON/],
    ["no object", "delivery null", /not an object/],
    ["code that is not text", request({ code: 1 }), /code/],
    ["code that is too long", request({ code: "x".repeat(10241) }), /longer than 10240/],
    // An unpaired surrogate counts for 3 bytes: the relay's client counts the same.
    [
      "code that is too long in unpaired surrogates",
      request({ code: "\ud800".repeat(3414) }),
      /longer than 10240/,
    ],
    ["code with a NUL character", request({ code: "a\0b" }), /NUL/],
    ["too many contexts", request({ contexts: Array(26).fill({}) }), /at most 25/],
    ["a context that is not an object", request({ contexts: [1] }), /objects/],
  ] as const) {
    it(`is refused: ${name}`, async () => {
      const reply = await answerRequest(Buffer.from(text));
      assert.ok("error" in reply);
      assert.equal(reply.error.code, "invalid_request");
      assert.match(reply.error.message, message);
    });
  }
});
