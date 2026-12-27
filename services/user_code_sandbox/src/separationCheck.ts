/**
 * Checks, on the machine the container runs on, that Linux keeps two runs apart.
 * The attack tests check the same on the machine that runs them: another kernel,
 * and settings that can differ.
 */

import { execFile, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { setTimeout as wait } from "node:timers/promises";
import { promisify } from "node:util";

import { KILL_GRACE_MS, SEPARATION_CHECK_TIME_LIMIT_MS } from "./limits.ts";
import { takeRunUser, type RunUser } from "./runUser.ts";
import type { ProbeReport } from "./separationProbe.ts";

const PROBE_FILE = fileURLToPath(new URL("separationProbe.ts", import.meta.url));
/** One per attempt of the probe. */
export const ATTEMPT_COUNT = 14;

/**
 * What a run could do to another one, to the supervisor or to its socket.
 * Empty when Linux refuses all of it. Throws when it cannot be checked.
 */
export async function findSeparationProblems(socketDir: string): Promise<string[]> {
  const other = takeRunUser();
  const prober = takeRunUser();
  // Stands for another run. Ends by itself if this process is gone before it.
  const otherRun = spawn("sleep", ["60"], {
    uid: other.id,
    gid: other.id,
    env: {},
    stdio: "ignore",
  });
  try {
    await new Promise((resolve, reject) => {
      otherRun.once("spawn", resolve).once("error", reject);
    });
    const { stdout } = await promisify(execFile)(
      process.execPath,
      [PROBE_FILE, process.pid, otherRun.pid, other.id, socketDir].map(String),
      { uid: prober.id, gid: prober.id, env: {}, timeout: SEPARATION_CHECK_TIME_LIMIT_MS },
    );
    const problems = describeProblems(JSON.parse(stdout) as ProbeReport);
    if (!(await endProcesses(other))) problems.push("What a run starts could not be ended");
    return problems;
  } finally {
    otherRun.kill("SIGKILL");
  }
}

/** Only a refusal counts: any other error means that the attempt proves nothing. */
export function describeProblems(report: ProbeReport): string[] {
  const attempts = Object.entries(report);
  const problems = attempts
    .filter(([, answer]) => answer !== "EACCES" && answer !== "EPERM")
    .map(([name, answer]) => `A run was not refused to ${name}: ${answer}`);
  if (attempts.length !== ATTEMPT_COUNT) {
    problems.push(`${attempts.length} of ${ATTEMPT_COUNT} attempts were made`);
  }
  return problems;
}

/** Whether the processes of `user` were found, killed and are gone. */
async function endProcesses(user: RunUser): Promise<boolean> {
  if (user.killProcesses() === 0) return false;
  const endsAt = performance.now() + KILL_GRACE_MS;
  while (performance.now() < endsAt) {
    await wait(5);
    if (user.killProcesses() === 0) return true;
  }
  return false;
}
