/** Starts the process of one run, and makes sure that it ends. */

import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { KILL_GRACE_MS, MAX_REPLY_BYTES, RUN_TIME_LIMIT_MS } from "./limits.ts";
import { runError } from "./protocol.ts";

const APP_DIR = fileURLToPath(new URL("..", import.meta.url));
const RUN_FILE = fileURLToPath(new URL("run.ts", import.meta.url));

const NODE_OPTIONS = [
  // A second barrier only: Node's documentation says that it does not stop
  // malicious code. It leaves reading the application and nothing else.
  "--permission",
  `--allow-fs-read=${APP_DIR}`,
  "--expose-gc",
  "--max-old-space-size=64",
  "--max-semi-space-size=1",
];

export interface RunProcessOptions {
  runFile?: string;
  nodeOptions?: string[];
  timeLimitMs?: number;
  killGraceMs?: number;
  /** Called with the process id before the process gets any input. */
  makeFirstToBeKilled?: (pid: number) => void;
  /** Kills the process and whatever it started. */
  killProcess?: (pid: number) => void;
  /** Called when a killed process is still there after the grace period. */
  onStuck?: () => void;
}

/** When memory runs out, the kernel kills the process with the highest score. */
function setHighestOomScore(pid: number): void {
  writeFileSync(`/proc/${pid}/oom_score_adj`, "1000");
}

function exitSupervisor(): void {
  console.error("A killed run is still there: exiting, so that the container is started again");
  process.exit(1);
}

/**
 * Run the request in `requestLine` in a process of its own. Resolves with the
 * reply line once that process is gone, so the next run never overlaps it.
 * Aborting `signal` kills it.
 */
export function runInOwnProcess(
  requestLine: string,
  signal: AbortSignal,
  {
    runFile = RUN_FILE,
    nodeOptions = NODE_OPTIONS,
    timeLimitMs = RUN_TIME_LIMIT_MS,
    killGraceMs = KILL_GRACE_MS,
    makeFirstToBeKilled = setHighestOomScore,
    killProcess = killGroup,
    onStuck = exitSupervisor,
  }: RunProcessOptions = {},
): Promise<string> {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [...nodeOptions, runFile], {
      cwd: APP_DIR,
      // Nothing of the supervisor's environment. Dates are in UTC.
      env: { TZ: "UTC" },
      // What the process says on stderr is dropped: it can hold trade data.
      stdio: ["pipe", "pipe", "ignore"],
      // Its own process group, so that whatever it starts is killed with it.
      detached: true,
    });

    let failure: string | null = null;
    let graceTimer: NodeJS.Timeout | undefined;
    const kill = (reply: string): void => {
      failure ??= reply;
      if (child.pid !== undefined) killProcess(child.pid);
      graceTimer ??= setTimeout(onStuck, killGraceMs);
    };

    const timer = setTimeout(() => {
      kill(
        toLine(runError("timed_out", `The code took longer than ${timeLimitMs / 1000} s in total`)),
      );
    }, timeLimitMs);
    const abort = (): void => {
      kill(toLine(runError("timed_out", "The run was cancelled")));
    };
    signal.addEventListener("abort", abort, { once: true });

    const chunks: Buffer[] = [];
    let byteCount = 0;
    child.stdout.on("data", (chunk: Buffer) => {
      byteCount += chunk.length;
      if (byteCount > MAX_REPLY_BYTES) kill(crashed("The run sent a reply that is too long"));
      else chunks.push(chunk);
    });

    const finish = (reply: string): void => {
      clearTimeout(timer);
      clearTimeout(graceTimer);
      signal.removeEventListener("abort", abort);
      child.stdout.destroy();
      resolve(reply);
    };
    child.on("error", (error) => {
      console.error("The process of a run could not be started:", error.message);
      if (child.pid === undefined) finish(crashed("The run could not be started"));
    });
    child.on("exit", (exitCode) => {
      // Whatever the process started itself does not outlive it.
      if (child.pid !== undefined) killProcess(child.pid);
      const reply = (): string => {
        if (failure !== null) return failure;
        const output = Buffer.concat(chunks);
        const isOneLine = output.length > 1 && output.indexOf("\n") === output.length - 1;
        if (exitCode === 0 && isOneLine) return output.toString("utf8");
        return crashed("The code ended the process it ran in, probably by using too much memory");
      };
      if (child.stdout.readableEnded || failure !== null) finish(reply());
      else {
        child.stdout.once("close", () => {
          finish(reply());
        });
      }
    });

    // The process can be gone before it has read everything.
    child.stdin.on("error", () => undefined);
    if (child.pid === undefined) return;
    if (signal.aborted) {
      abort();
      return;
    }
    try {
      makeFirstToBeKilled(child.pid);
    } catch (error) {
      console.error("The kill priority of a run could not be set:", error);
      kill(crashed("The run could not be started"));
      return;
    }
    child.stdin.end(requestLine);
  });
}

function crashed(message: string): string {
  return toLine(runError("crashed", message));
}

export function toLine(reply: object): string {
  return `${JSON.stringify(reply)}\n`;
}

function killGroup(pid: number): void {
  try {
    process.kill(-pid, "SIGKILL");
  } catch (error) {
    // ESRCH: nothing of the group is left. macOS says EPERM for a group whose
    // only process has ended and was not collected yet.
    const { code } = error as NodeJS.ErrnoException;
    if (code !== "ESRCH" && code !== "EPERM") throw error;
  }
}
