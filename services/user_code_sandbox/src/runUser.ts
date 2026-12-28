/**
 * The system user of a run. Each run gets one of its own, so that code that
 * escaped the engine and Node still cannot read or change another run, the
 * requests that wait in the supervisor, or its socket: Linux refuses it.
 */

import { readdirSync, readFileSync } from "node:fs";

/** No user of the image has an id in this range, and any Docker setup allows it. */
export const FIRST_RUN_USER_ID = 20_000;
export const LAST_RUN_USER_ID = 59_999;

export interface RunUser {
  /** Also the id of its group. */
  id: number;
  /** Kills every process of this user. Returns how many there were. */
  killProcesses: () => number;
}

let nextId = FIRST_RUN_USER_ID;

/** A user that no run has had since the container started, until all have been used once. */
export function takeRunUser(): RunUser {
  const id = nextId;
  nextId = id === LAST_RUN_USER_ID ? FIRST_RUN_USER_ID : id + 1;
  return { id, killProcesses: () => killProcessesOf(id) };
}

function killProcessesOf(userId: number): number {
  const pids = findProcessesOf(userId);
  for (const pid of pids) {
    try {
      process.kill(pid, "SIGKILL");
    } catch (error) {
      // ESRCH: it ended in between.
      if ((error as NodeJS.ErrnoException).code !== "ESRCH") throw error;
    }
  }
  return pids.length;
}

/** The processes of a user that have not ended. */
export function findProcessesOf(userId: number, procDir = "/proc"): number[] {
  return readdirSync(procDir)
    .filter((name) => /^\d+$/.test(name))
    .filter((pid) => {
      let status: string;
      try {
        status = readFileSync(`${procDir}/${pid}/status`, "utf8");
      } catch {
        return false; // It ended in between.
      }
      // Not the owner of the directory, which a process can hide. Z: it has
      // ended and only its entry is left. The name of a process, which it
      // chooses, cannot hold a line break here: the kernel escapes it.
      return new RegExp(`^Uid:\\t${userId}\\t`, "m").test(status) && !/^State:\tZ/m.test(status);
    })
    .map(Number);
}
