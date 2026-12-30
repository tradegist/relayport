import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it, type TestContext } from "node:test";
import { setTimeout as wait } from "node:timers/promises";

import { createSupervisor, withWaitedMs } from "./supervisor.ts";

type Run = NonNullable<Parameters<typeof createSupervisor>[0]>;

async function start(test: TestContext, run: Run, requestTimeLimitMs?: number): Promise<string> {
  for (const method of ["log", "warn", "error"] as const) {
    test.mock.method(console, method, () => undefined);
  }
  const directory = mkdtempSync(join(tmpdir(), "sandbox-"));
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

function request(kind = "delivery", contexts: unknown[] = []): string {
  return `${kind} ${JSON.stringify({ code: "return [1]", contexts })}\n`;
}

/** A request that had its turn at once still waits a few milliseconds on a busy computer. */
function assertAnsweredAtOnce(reply: string, expected: string): void {
  const [waitedMs = ""] = reply.split(" ", 1);
  assert.match(waitedMs, /^\d{1,2}$/);
  assert.equal(reply.slice(waitedMs.length + 1), expected);
}

const answer: Run = () => Promise.resolve('{"results":[]}\n');

describe("the supervisor", () => {
  it("answers with the reply of the run", async (test) => {
    assertAnsweredAtOnce(await send(await start(test, answer), request()), '{"results":[]}\n');
  });

  it("puts the time a request waited for its turn in front of its reply", async (test) => {
    const path = await start(test, async () => {
      await wait(120);
      return '{"results":[]}\n';
    });
    const first = send(path, request());
    await wait(20);
    const second = await send(path, request());
    assertAnsweredAtOnce(await first, '{"results":[]}\n');
    const [waitedMs, reply] = second.split(" ");
    assert.equal(reply, '{"results":[]}\n');
    assert.ok(Number(waitedMs) >= 60 && Number(waitedMs) <= 500, waitedMs);
  });

  it("does not let a run choose the waiting time", async (test) => {
    const path = await start(test, () => Promise.resolve('999 {"results":[]}\n'));
    assertAnsweredAtOnce(await send(path, request()), '999 {"results":[]}\n');
  });

  for (const [waitedMs, written] of [
    [-5, "0"],
    [12.6, "13"],
    [Number.NaN, "0"],
    [1e12, "9999999"],
  ] as const) {
    it(`writes a waiting time of ${waitedMs} ms as ${written}`, () => {
      assert.equal(withWaitedMs(waitedMs, "{}\n"), `${written} {}\n`);
    });
  }

  for (const [name, text, message] of [
    ["a request without a kind", "{}\n", /must start with/],
    ["an unknown kind", request("other"), /must start with/],
    ["a request that is too long", request("preview", ["x".repeat(1024 * 1024)]), /longer than/],
  ] as const) {
    it(`refuses ${name}`, async (test) => {
      const reply = JSON.parse((await send(await start(test, answer), text)).slice(2)) as {
        error: { code: string; message: string };
      };
      assert.equal(reply.error.code, "invalid_request");
      assert.match(reply.error.message, message);
    });
  }

  it("passes a request on without reading it", async (test) => {
    const path = await start(test, (line) => Promise.resolve(line.toString()));
    assertAnsweredAtOnce(await send(path, "preview not JSON\n"), "preview not JSON");
  });

  it("does not wait for a request that never comes", async (test) => {
    const path = await start(test, answer, 50);
    assert.match(await send(path, "deliv"), /did not arrive in time/);
  });

  it("answers busy when too many runs wait", async (test) => {
    const path = await start(test, () => new Promise<string>(() => undefined));
    const sockets = Array.from({ length: 5 }, () => connect(path));
    for (const socket of sockets) socket.write(request("preview"));
    await wait(50);
    assert.match(await send(path, request("preview")), /"busy"/);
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
