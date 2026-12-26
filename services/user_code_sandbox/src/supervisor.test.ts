import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it, type TestContext } from "node:test";
import { setTimeout as wait } from "node:timers/promises";

import { createSupervisor } from "./supervisor.ts";

type Run = NonNullable<Parameters<typeof createSupervisor>[0]>;

async function start(test: TestContext, run: Run, requestTimeLimitMs?: number): Promise<string> {
  for (const method of ["log", "warn", "error"] as const) {
    test.mock.method(console, method, () => undefined);
  }
  const directory = mkdtempSync(join(tmpdir(), "cr-"));
  const path = join(directory, "s");
  const server = createSupervisor(run, requestTimeLimitMs);
  server.listen(path);
  await once(server, "listening");
  test.after(() => {
    server.close();
    rmSync(directory, { recursive: true, force: true });
  });
  return path;
}

async function send(path: string, text: string): Promise<string> {
  const socket = connect(path);
  socket.write(text);
  let reply = "";
  for await (const chunk of socket) reply += String(chunk);
  return reply;
}

function request(fields: object = {}): string {
  return `${JSON.stringify({ kind: "delivery", code: "return [1]", trades: [], ...fields })}\n`;
}

const answer: Run = () => Promise.resolve('{"results":[]}\n');

describe("the supervisor", () => {
  it("answers with the reply of the run", async (test) => {
    assert.equal(await send(await start(test, answer), request()), '{"results":[]}\n');
  });

  for (const [name, text, message] of [
    ["text that is not JSON", "nonsense\n", /not JSON/],
    ["an unknown kind", request({ kind: "other" }), /kind/],
    ["code that is not text", request({ code: 1 }), /code/],
    ["code that is too long", request({ code: "x".repeat(10241) }), /longer than 10240/],
    ["code with a NUL character", request({ code: "a\0b" }), /NUL/],
    ["too many trades", request({ trades: Array(26).fill({}) }), /at most 25/],
    ["a trade that is not an object", request({ trades: [1] }), /objects/],
    [
      "a request that is too long",
      request({ trades: [{ a: "x".repeat(1024 * 1024) }] }),
      /longer than 1048576/,
    ],
  ] as const) {
    it(`refuses ${name}`, async (test) => {
      const reply = JSON.parse(await send(await start(test, answer), text)) as {
        error: { code: string; message: string };
      };
      assert.equal(reply.error.code, "invalid_request");
      assert.match(reply.error.message, message);
    });
  }

  it("does not wait for a request that never comes", async (test) => {
    const path = await start(test, answer, 50);
    assert.match(await send(path, '{"kind":'), /did not arrive in time/);
  });

  it("answers busy when too many runs wait", async (test) => {
    const path = await start(test, () => new Promise<string>(() => undefined));
    const sockets = Array.from({ length: 5 }, () => connect(path));
    for (const socket of sockets) socket.write(request({ kind: "preview" }));
    await wait(50);
    assert.match(await send(path, request({ kind: "preview" })), /"busy"/);
    for (const socket of sockets) socket.destroy();
  });

  it("cancels the run of a client that hangs up, and drops one that waits", async (test) => {
    const signals: AbortSignal[] = [];
    const path = await start(test, async (_line, signal) => {
      signals.push(signal);
      await once(signal, "abort");
      return "{}\n";
    });
    const running = connect(path);
    running.write(request());
    await wait(30);
    const waiting = connect(path);
    waiting.write(request());
    await wait(30);
    waiting.destroy();
    await wait(30);
    running.destroy();
    await wait(30);
    assert.equal(signals.length, 1);
    assert.equal(signals[0]?.aborted, true);
  });
});
