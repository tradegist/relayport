import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { ATTEMPT_COUNT, describeProblems } from "./separationCheck.ts";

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
