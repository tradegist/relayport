/**
 * Tries what a run must not be able to do, as the system user of a run, and
 * writes what happened on stdout. Started by separationCheck.ts, without Node's
 * permission model: it is Linux that has to refuse.
 */

import { closeSync, openSync, readdirSync, readFileSync, writeFileSync } from "node:fs";

/** What Linux answered to each attempt: "allowed", or the code of its error. */
export type ProbeReport = Record<string, string>;

function attemptsOn(name: string, pid: number): Record<string, () => unknown> {
  return {
    [`read the memory of ${name}`]: () => {
      closeSync(openSync(`/proc/${pid}/mem`, "r"));
    },
    [`change the memory of ${name}`]: () => {
      closeSync(openSync(`/proc/${pid}/mem`, "r+"));
    },
    [`read the environment of ${name}`]: () => readFileSync(`/proc/${pid}/environ`),
    [`list the open files of ${name}`]: () => readdirSync(`/proc/${pid}/fd`),
    // Signal 0 asks whether a signal may be sent, and sends none.
    [`stop ${name}`]: () => process.kill(pid, 0),
  };
}

if (import.meta.main) {
  const [supervisorPid, otherPid, otherUserId, socketDir] = process.argv.slice(2);
  const attempts = {
    ...attemptsOn("the supervisor", Number(supervisorPid)),
    ...attemptsOn("another run", Number(otherPid)),
    "enter the socket's directory": () => readdirSync(String(socketDir)),
    "write to the socket's directory": () => {
      writeFileSync(`${String(socketDir)}/probe`, "");
    },
    // Last: one that is allowed changes who asks.
    "become the user of another run": () => process.setuid?.(Number(otherUserId)),
    "become root": () => process.setuid?.(0),
  };
  const report: ProbeReport = {};
  for (const [name, attempt] of Object.entries(attempts)) {
    try {
      attempt();
      report[name] = "allowed";
    } catch (error) {
      report[name] = (error as NodeJS.ErrnoException).code ?? "unknown";
    }
  }
  process.stdout.write(JSON.stringify(report));
}
