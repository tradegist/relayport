import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { setImmediate as nextTurn } from "node:timers/promises";

import type { RunKind } from "./protocol.ts";
import { RunQueue } from "./runQueue.ts";

/** A queue whose jobs end when the test says so, and the names of those that started. */
function setUp(limits = { delivery: 2, check: 2, preview: 2 }) {
  const queue = new RunQueue(limits);
  const started: string[] = [];
  const running = new Map<string, () => void>();
  return {
    started,
    add: (kind: RunKind, name: string) =>
      queue.add(kind, async () => {
        started.push(name);
        await new Promise<void>((resolve) => running.set(name, resolve));
      }),
    finish: async (name: string) => {
      running.get(name)?.();
      await nextTurn();
    },
    queue,
  };
}

describe("RunQueue", () => {
  it("runs one job at a time, deliveries before previews", async () => {
    const { add, finish, started } = setUp();
    add("preview", "preview 1");
    add("preview", "preview 2");
    add("delivery", "delivery 1");
    add("delivery", "delivery 2");
    assert.deepEqual(started, ["preview 1"]);
    await finish("preview 1");
    assert.deepEqual(started, ["preview 1", "delivery 1"]);
    await finish("delivery 1");
    await finish("delivery 2");
    assert.deepEqual(started, ["preview 1", "delivery 1", "delivery 2", "preview 2"]);
  });

  it("gives the check of a save its turn before the previews, and after the deliveries", async () => {
    const { add, finish, started } = setUp();
    add("preview", "preview 1");
    add("preview", "preview 2");
    add("check", "check");
    add("delivery", "delivery");
    for (const name of ["preview 1", "delivery", "check"]) await finish(name);
    assert.deepEqual(started, ["preview 1", "delivery", "check", "preview 2"]);
  });

  it("refuses a job when too many of its kind wait", () => {
    const { add } = setUp({ delivery: 1, check: 1, preview: 1 });
    assert.ok(add("preview", "runs"));
    assert.ok(add("preview", "waits"));
    assert.equal(add("preview", "refused"), null);
    assert.ok(add("delivery", "waits too"));
    assert.equal(add("delivery", "refused too"), null);
    // Previews that wait take no place of a check.
    assert.ok(add("check", "waits as well"));
    assert.equal(add("check", "refused as well"), null);
  });

  it("does not run a job that was taken out", async () => {
    const { add, finish, started } = setUp();
    add("delivery", "first");
    const takeOut = add("delivery", "second");
    add("delivery", "third");
    takeOut?.();
    await finish("first");
    assert.deepEqual(started, ["first", "third"]);
  });

  it("goes on after a job that fails", async (test) => {
    test.mock.method(console, "error", () => undefined);
    const { add, queue, started } = setUp();
    queue.add("delivery", () => Promise.reject(new Error("no")));
    add("delivery", "next");
    await nextTurn();
    assert.deepEqual(started, ["next"]);
  });
});
