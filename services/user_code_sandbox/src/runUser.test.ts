import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";

import { findProcessesOf, FIRST_RUN_USER_ID, LAST_RUN_USER_ID, takeRunUser } from "./runUser.ts";

describe("takeRunUser", () => {
  it("gives every run another user, and starts again after the last one", () => {
    const count = LAST_RUN_USER_ID - FIRST_RUN_USER_ID + 1;
    const first = takeRunUser().id;
    const ids = new Set([first]);
    for (let n = 1; n < count; n++) ids.add(takeRunUser().id);
    assert.equal(ids.size, count);
    assert.equal(Math.min(...ids), FIRST_RUN_USER_ID);
    assert.equal(Math.max(...ids), LAST_RUN_USER_ID);
    assert.equal(takeRunUser().id, first);
  });
});

describe("findProcessesOf", () => {
  it("finds the processes of that user that have not ended", (t) => {
    const procDir = mkdtempSync(join(tmpdir(), "proc-"));
    t.after(() => {
      rmSync(procDir, { recursive: true });
    });
    const add = (name: string, status: string): void => {
      mkdirSync(join(procDir, name));
      writeFileSync(join(procDir, name, "status"), status);
    };
    add("7", "Name:\tnode\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\n");
    add("20", "Name:\tnode\nState:\tR (running)\nUid:\t20001\t20001\t20001\t20001\n");
    add("21", "Name:\tnode\nState:\tZ (zombie)\nUid:\t20001\t20001\t20001\t20001\n");
    add("22", "Name:\tnode\nState:\tT (stopped)\nUid:\t20001\t20001\t20001\t20001\n");
    add("23", "Name:\tnode\nState:\tR (running)\nUid:\t20002\t20002\t20002\t20002\n");
    add("24", "Name:\tnode\nState:\tR (running)\nUid:\t200011\t200011\t200011\t200011\n");
    add("self", "Name:\tnode\nState:\tR (running)\nUid:\t20001\t20001\t20001\t20001\n");
    mkdirSync(join(procDir, "25"));
    assert.deepEqual(findProcessesOf(20_001, procDir), [20, 22]);
  });
});
