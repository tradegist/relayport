import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it, type TestContext } from "node:test";
import { setTimeout as wait } from "node:timers/promises";

import { createSupervisor, findNodeVersionProblem, withWaitedMs } from "./supervisor.ts";

type Run = NonNullable<Parameters<typeof createSupervisor>[0]>;

async function start(
  test: TestContext,
  run: Run,
  requestTimeLimitMs?: number,
  onBroken?: () => void,
): Promise<string> {
  for (const method of ["log", "warn", "error"] as const) {
    test.mock.method(console, method, () => undefined);
  }
  const directory = mkdtempSync(join(tmpdir(), "sandbox-"));
  const path = join(directory, "s");
  const server = createSupervisor(run, requestTimeLimitMs, onBroken);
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

  it("gives a check its turn before a preview that waits", async (test) => {
    const started: string[] = [];
    const path = await start(test, async (line) => {
      started.push(line.toString("latin1", 0, 9).split(" ", 1)[0] ?? "");
      await wait(40);
      return '{"results":[]}\n';
    });
    const replies = [send(path, request("preview"))];
    await wait(10);
    replies.push(send(path, request("preview")));
    await wait(10);
    replies.push(send(path, request("check")));
    await Promise.all(replies);
    assert.deepEqual(started, ["preview", "check", "preview"]);
  });

  describe("after a run that was killed", () => {
    const CRASHED = '{"error":{"code":"crashed","message":"killed","line":null}}\n';
    const TIMED_OUT = '{"error":{"code":"timed_out","message":"too slow","line":null}}\n';
    const isCheckOfTheContainer = (line: Buffer): boolean => line.toString().startsWith("check ");

    for (const killed of [CRASHED, TIMED_OUT]) {
      it(`says that the code did not start when code that does nothing is killed too: ${killed.slice(18, 27)}`, async (test) => {
        let brokenCount = 0;
        const path = await start(
          test,
          () => Promise.resolve(killed),
          undefined,
          () => (brokenCount += 1),
        );
        const reply = await send(path, request());
        assert.match(reply, /^\d+ \{"error":\{"code":"not_started"/);
        await wait(20);
        assert.equal(brokenCount, 1);
      });
    }

    it("answers with the failure of the run when the container still runs code", async (test) => {
      let brokenCount = 0;
      const checks: string[] = [];
      const path = await start(
        test,
        (line) => {
          if (!isCheckOfTheContainer(line)) return Promise.resolve(CRASHED);
          checks.push(line.toString());
          return Promise.resolve('{"results":[]}\n');
        },
        undefined,
        () => (brokenCount += 1),
      );
      assertAnsweredAtOnce(await send(path, request()), CRASHED);
      assert.deepEqual(checks, ['check {"code":"return [1]","contexts":[]}']);
      assert.equal(brokenCount, 0);
    });

    it("asks nothing more after a run that ended by itself", async (test) => {
      let runCount = 0;
      const syntaxError = '{"error":{"code":"syntax_error","message":"x","line":1}}\n';
      const path = await start(test, () => {
        runCount += 1;
        return Promise.resolve(syntaxError);
      });
      assertAnsweredAtOnce(await send(path, request()), syntaxError);
      assert.equal(runCount, 1);
    });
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

describe("findNodeVersionProblem", () => {
  for (const version of ["v26.15.1", "v26.15.2", "v26.16.0", "v27.0.0", "v100.0.0"]) {
    it(`finds none for ${version}`, () => {
      assert.equal(findNodeVersionProblem(version, "26.15.1"), null);
    });
  }

  for (const version of ["v26.15.0", "v26.14.9", "v26.9.30", "v24.22.2"]) {
    it(`refuses ${version}`, () => {
      assert.match(findNodeVersionProblem(version, "26.15.1") ?? "", /older than 26\.15\.1/);
    });
  }

  for (const version of ["", "v26", "v26.x.1", "nonsense"]) {
    it(`refuses a version it cannot read: ${JSON.stringify(version)}`, () => {
      assert.match(findNodeVersionProblem(version, "26.15.1") ?? "", /cannot be read/);
    });
  }
});
