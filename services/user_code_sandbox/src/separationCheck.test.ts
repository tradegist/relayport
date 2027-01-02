import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { ATTEMPT_COUNT, describeProblems, findLeftoverObjectProblems } from "./separationCheck.ts";

// The check itself needs root and Linux: tests/e2e/test_separation_check.py.
describe("describeProblems", () => {
  const refused = Object.fromEntries(
    Array.from({ length: ATTEMPT_COUNT }, (_, n) => [`do ${n}`, n % 2 ? "EACCES" : "EPERM"]),
  );

  it("finds none when everything was refused", () => {
    assert.deepEqual(describeProblems(refused), []);
  });

  for (const answer of ["allowed", "ENOENT", "unknown"]) {
    it(`reports an attempt that ended with ${answer}`, () => {
      assert.deepEqual(describeProblems({ ...refused, "do 3": answer }), [
        `A run was not refused to do 3: ${answer}`,
      ]);
    });
  }

  it("reports a probe that did not try everything", () => {
    assert.deepEqual(describeProblems({}), [`0 of ${ATTEMPT_COUNT} attempts were made`]);
  });
});

// That the kernel then refuses each object is tried on the container: tests/e2e/test_container.py.
describe("findLeftoverObjectProblems", () => {
  const NONE_ALLOWED: Record<string, string> = {
    "/proc/sys/kernel/shmmni": "0\n",
    "/proc/sys/kernel/msgmni": "0\n",
    "/proc/sys/kernel/sem": "0\t0\t0\t0\n",
    "/proc/sys/fs/mqueue/queues_max": "0\n",
  };
  const read =
    (settings: Record<string, string>) =>
    (file: string): string => {
      const setting = settings[file];
      if (setting === undefined) throw Object.assign(new Error("no file"), { code: "ENOENT" });
      return setting;
    };

  it("finds none when the kernel allows no object that outlives its run", () => {
    assert.deepEqual(findLeftoverObjectProblems(read(NONE_ALLOWED)), []);
  });

  for (const [file, setting] of [
    ["/proc/sys/kernel/shmmni", "4096\n"],
    ["/proc/sys/kernel/msgmni", "32000\n"],
    ["/proc/sys/kernel/sem", "0\t0\t0\t128\n"],
    ["/proc/sys/fs/mqueue/queues_max", "256\n"],
    ["/proc/sys/kernel/shmmni", "\n"],
  ] as const) {
    it(`reports ${file} when it is ${JSON.stringify(setting)}`, () => {
      const problems = findLeftoverObjectProblems(read({ ...NONE_ALLOWED, [file]: setting }));
      assert.equal(problems.length, 1);
      assert.match(problems[0] ?? "", new RegExp(`${file} is not 0$`));
    });
  }

  it("reports a setting that cannot be read: nothing then says that none is allowed", () => {
    const others = Object.fromEntries(
      Object.entries(NONE_ALLOWED).filter(([file]) => file !== "/proc/sys/kernel/sem"),
    );
    assert.deepEqual(findLeftoverObjectProblems(read(others)), [
      "Whether a run can leave System V semaphores behind could not be read: ENOENT",
    ]);
  });
});
