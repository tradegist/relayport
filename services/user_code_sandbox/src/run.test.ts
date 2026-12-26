import assert from "node:assert/strict";
import { it } from "node:test";
import { setTimeout } from "node:timers/promises";

import { runUserCode } from "./run.ts";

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

  const trades = [1, 2, 3, 4, 5].map((n) => ({ n }));
  await runUserCode({ kind: "preview", code: "return [n]", trades });
  // The registry reports later what the collections during the run found.
  await setTimeout(20);

  assert.equal(created, 5);
  // The last engine may still be there.
  assert.ok(givenBack >= 4, `only ${givenBack} of 5 engine memories were given back`);
});
