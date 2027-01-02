import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { after, describe, it } from "node:test";
import { setTimeout as wait } from "node:timers/promises";

import { killGroup, runInOwnProcess, type RunProcessOptions } from "./runProcess.ts";

// Inside the application: the process of a run can read nothing else.
const scripts = mkdtempSync(join(import.meta.dirname, "..", "node_modules", ".run-process-test-"));
after(() => {
  rmSync(scripts, { recursive: true });
});

/** What needs root and Linux is tested on the container (tests/e2e). */
const AS_CURRENT_USER: RunProcessOptions = { startCommand: [], takeUser: () => null };

/** Run a script in place of run.ts. It answers as a run does: with `results`, or an error. */
async function runScript(source: string, options: RunProcessOptions = {}, signal?: AbortSignal) {
  const file = join(scripts, `${crypto.randomUUID()}.mjs`);
  writeFileSync(file, source);
  const line = await runInOwnProcess(
    Buffer.from("the request"),
    signal ?? new AbortController().signal,
    {
      ...AS_CURRENT_USER,
      runFile: file,
      ...options,
    },
  );
  return JSON.parse(line) as { error?: { code: string; message: string } } & Record<
    string,
    unknown
  >;
}

describe("runInOwnProcess", () => {
  it("runs the user's code of a request", async () => {
    const request = `preview ${JSON.stringify({ code: "return [$context.a]", contexts: [{ a: 1 }] })}`;
    const line = await runInOwnProcess(
      Buffer.from(request),
      new AbortController().signal,
      AS_CURRENT_USER,
    );
    assert.deepEqual(JSON.parse(line), { results: [{ cells: [1] }] });
  });

  it("passes the request on and the reply back", async () => {
    const echo = `
      let text = "";
      for await (const chunk of process.stdin) text += chunk;
      console.log(JSON.stringify({ results: [text] }));`;
    assert.deepEqual(await runScript(echo), { results: ["the request"] });
  });

  it("gives the process an empty environment", async () => {
    const reply = await runScript(
      "console.log(JSON.stringify({ results: Object.keys(process.env) }))",
    );
    // macOS adds the second one to every process.
    assert.deepEqual(
      (reply.results as string[]).filter((name) => name !== "__CF_USER_TEXT_ENCODING"),
      ["TZ"],
    );
  });

  // The network is not tried here: these tests also run on a Node whose permission model does
  // not cover it. The container's tests do (tests/e2e/test_container.py).
  it("lets the process start no other and no thread, and read or write no file", async () => {
    const reply = await runScript(`
      const tries = {
        process: async () => (await import("node:child_process")).execFileSync("true"),
        write: async () => (await import("node:fs")).writeFileSync("/tmp/left-behind", "x"),
        read: async () => (await import("node:fs")).readFileSync("/etc/hosts"),
        worker: async () => new (await import("node:worker_threads")).Worker("1", { eval: true }),
      };
      const codes = {};
      for (const [name, attempt] of Object.entries(tries)) {
        codes[name] = await attempt().then(() => "allowed", (e) => e.cause?.code ?? e.code);
      }
      console.log(JSON.stringify({ results: [codes] }));
    `);
    const [codes] = reply.results as Record<string, string>[];
    assert.deepEqual(codes, {
      process: "ERR_ACCESS_DENIED",
      write: "ERR_ACCESS_DENIED",
      read: "ERR_ACCESS_DENIED",
      worker: "ERR_ACCESS_DENIED",
    });
  });

  it("kills a process that is over its time, and resolves once it is gone", async () => {
    let pid = 0;
    const reply = await runScript("while (true);", {
      timeLimitMs: 200,
      killProcess: (id) => {
        pid = id;
        killGroup(id);
      },
    });
    assert.equal(reply.error?.code, "timed_out");
    assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
  });

  it("kills a process whose client has hung up", async () => {
    const hangUp = new AbortController();
    const reply = runScript("while (true);", {}, hangUp.signal);
    await wait(50);
    hangUp.abort();
    assert.equal((await reply).error?.code, "timed_out");
  });

  it("kills a process that writes too much", async () => {
    // Waits for each write to be read: it would run out of memory itself otherwise.
    const reply = await runScript(`
      import { once } from "node:events";
      while (true) {
        if (!process.stdout.write("x".repeat(65536))) await once(process.stdout, "drain");
      }`);
    assert.equal(reply.error?.code, "crashed");
    assert.match(reply.error.message, /too long/);
  });

  for (const [name, source] of [
    ["no reply", ""],
    ["a reply without a line end", "process.stdout.write('{}')"],
    ["two replies", "console.log('{}\\n{}')"],
    ["a reply and a failure", "console.log('{}'); process.exitCode = 1"],
    ["a process that is killed", "console.log('{}'); process.kill(process.pid, 'SIGKILL')"],
  ] as const) {
    it(`reports ${name} as a crash`, async () => {
      assert.equal((await runScript(source)).error?.code, "crashed");
    });
  }

  const sayAsARun = (reply: object): string =>
    `console.log(${JSON.stringify(JSON.stringify(reply))})`;

  // Code that controls the output of its run escaped the engine and Node. The relay takes
  // `busy` for "try again in a moment", without an end and without telling anybody.
  for (const code of ["busy", "not_started", "timed_out", "crashed"]) {
    it(`does not pass on "${code}" when the process of the run says it`, async (test) => {
      test.mock.method(console, "error", () => undefined);
      const reply = await runScript(
        sayAsARun({ error: { code, message: "said by the run", line: null } }),
      );
      assert.equal(reply.error?.code, "crashed");
      assert.doesNotMatch(reply.error.message, /said by the run/);
    });
  }

  for (const code of ["syntax_error", "invalid_request"]) {
    it(`passes on "${code}", which the process of a run says itself`, async () => {
      const said = { error: { code, message: "said by the run", line: null } };
      assert.deepEqual(await runScript(sayAsARun(said)), said);
    });
  }

  for (const [name, reply] of [
    ["an answer that is neither results nor an error", { busy: true }],
    ["results that are not a list", { results: null, error: { code: "busy" } }],
    ["an error after other fields", { message: "x", error: { code: "busy" } }],
  ] as const) {
    it(`reports ${name} as a crash`, async (test) => {
      test.mock.method(console, "error", () => undefined);
      assert.equal((await runScript(sayAsARun(reply))).error?.code, "crashed");
    });
  }

  it("ends what the process started itself", async () => {
    const reply = await runScript(
      `import { spawn } from "node:child_process";
       const { pid } = spawn("sleep", ["30"], { stdio: "ignore" });
       console.log(JSON.stringify({ results: [pid] }));
       process.exit(0);`,
      { nodeOptions: [] },
    );
    await wait(50);
    const [pid] = reply.results as number[];
    assert.ok(pid);
    assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
  });

  it("gives up on a killed process that stays, and does not resolve before it is gone", async () => {
    let pid = 0;
    let isResolved = false;
    const stuck = Promise.withResolvers<undefined>();
    const reply = runScript("while (true);", {
      timeLimitMs: 100,
      killGraceMs: 50,
      killProcess: (id) => {
        pid = id;
      },
      onStuck: () => {
        stuck.resolve(undefined);
      },
    }).then((value) => {
      isResolved = true;
      return value;
    });
    await stuck.promise;
    assert.equal(isResolved, false);
    process.kill(pid, "SIGKILL");
    assert.equal((await reply).error?.code, "timed_out");
  });

  it("reports a process that cannot be started as a run that did not start", async (test) => {
    test.mock.method(console, "error", () => undefined);
    const reply = await runScript("console.log('{}')", { startCommand: ["/nowhere/command"] });
    assert.equal(reply.error?.code, "not_started");
  });
});
