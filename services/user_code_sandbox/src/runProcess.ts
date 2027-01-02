/** Starts the process of one run, and makes sure that it ends. */

import { spawn } from "node:child_process";
import { setTimeout as wait } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { KILL_GRACE_MS, MAX_REPLY_BYTES, RUN_TIME_LIMIT_MS } from "./limits.ts";
import { runError } from "./protocol.ts";
import { takeRunUser, type RunUser } from "./runUser.ts";

const APP_DIR = fileURLToPath(new URL("..", import.meta.url));
const RUN_FILE = fileURLToPath(new URL("run.ts", import.meta.url));

/**
 * Starts the command after it as the first process that the kernel kills when
 * memory runs out. The supervisor may not set this for the process of another user.
 */
const FIRST_TO_BE_KILLED = ["choom", "-n", "1000", "--"];

/** Between two looks for processes of a run that has ended. */
const LEFTOVER_CHECK_MS = 5;

/**
 * How an answer starts that the process of a run may give itself: results, or that the code or
 * the request cannot be read. `busy`, `not_started`, `timed_out` and `crashed` are the
 * supervisor's to say. A run that writes one of them controls its own output, so it escaped the
 * engine and Node, and the relay would take its word for a refusal of the container. The relay
 * refuses a reply that gives a key twice, so the start of the line says which answer it is.
 */
const OWN_ANSWER_OF_A_RUN =
  /^\{"(?:results":\[|error":\{"code":"(?:syntax_error|invalid_request)",)/;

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
  /** The command that starts Node. */
  startCommand?: string[];
  /** `null` runs it as the current user: only root can start a process as another one. */
  takeUser?: () => RunUser | null;
  timeLimitMs?: number;
  killGraceMs?: number;
  /** Kills the process and whatever it started. */
  killProcess?: (pid: number) => void;
  /** Called when a process of the run is still there after the grace period. */
  onStuck?: () => void;
}

function exitSupervisor(): void {
  console.error("A killed run is still there: exiting, so that the container is started again");
  process.exit(1);
}

/**
 * Run the request in `requestLine` in a process and as a user of its own.
 * Resolves with the reply line once every process of that user is gone, so the
 * next run never overlaps it.
 * Aborting `signal` kills it.
 */
export function runInOwnProcess(
  requestLine: Buffer,
  signal: AbortSignal,
  {
    runFile = RUN_FILE,
    nodeOptions = NODE_OPTIONS,
    startCommand = FIRST_TO_BE_KILLED,
    takeUser = takeRunUser,
    timeLimitMs = RUN_TIME_LIMIT_MS,
    killGraceMs = KILL_GRACE_MS,
    killProcess = killGroup,
    onStuck = exitSupervisor,
  }: RunProcessOptions = {},
): Promise<string> {
  return new Promise((resolve) => {
    const user = takeUser();
    const [command, ...args] = [...startCommand, process.execPath, ...nodeOptions, runFile];
    const child = spawn(command, args, {
      ...(user && { uid: user.id, gid: user.id }),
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
      user?.killProcesses();
      graceTimer ??= setTimeout(onStuck, killGraceMs);
    };
    /** Not only its group: a process can leave it, but not change its user. */
    const endUserProcesses = async (): Promise<void> => {
      graceTimer ??= setTimeout(onStuck, killGraceMs);
      while (user && user.killProcesses() > 0) await wait(LEFTOVER_CHECK_MS);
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
      // No code ran: the relay reports `not_started` as a failure of the container, not of the code.
      if (child.pid === undefined) {
        finish(toLine(runError("not_started", "The run could not be started")));
      }
    });
    child.on("exit", (exitCode) => {
      // Whatever the process started itself does not outlive it.
      if (child.pid !== undefined) killProcess(child.pid);
      // A failure here ends the supervisor, and with it every process of the container.
      void endUserProcesses().then(() => {
        if (child.stdout.closed || failure !== null) finish(reply());
        else {
          child.stdout.once("close", () => {
            finish(reply());
          });
        }
      });
      const reply = (): string => {
        if (failure !== null) return failure;
        const output = Buffer.concat(chunks);
        const isOneLine = output.length > 1 && output.indexOf("\n") === output.length - 1;
        if (exitCode === 0 && isOneLine) {
          if (OWN_ANSWER_OF_A_RUN.test(output.toString("latin1", 0, 64))) {
            return output.toString("utf8");
          }
          console.error("A run gave an answer that only the supervisor gives");
          return crashed("The code gave an answer that only the sandbox gives");
        }
        return crashed("The code ended the process it ran in, probably by using too much memory");
      };
    });

    // The process can be gone before it has read everything.
    child.stdin.on("error", () => undefined);
    if (child.pid === undefined) return;
    if (signal.aborted) {
      abort();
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

export function killGroup(pid: number): void {
  try {
    process.kill(-pid, "SIGKILL");
  } catch (error) {
    // ESRCH: nothing of the group is left. macOS says EPERM for a group whose
    // only process has ended and was not collected yet.
    const { code } = error as NodeJS.ErrnoException;
    if (code !== "ESRCH" && code !== "EPERM") throw error;
  }
}
