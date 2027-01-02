/**
 * The container's main process: takes requests on a Unix socket and starts
 * one process per run. It never runs a user's code itself, and reads nothing of
 * a request but its kind.
 *
 * Every reply starts with the milliseconds the request waited for its turn,
 * then a space. The supervisor writes that number itself, in front of what the
 * run answered: a run cannot change it.
 */

import { rmSync } from "node:fs";
import { createServer, type Server, type Socket } from "node:net";
import { dirname } from "node:path";
import { finished } from "node:stream/promises";

import {
  MAX_REQUEST_BYTES,
  MAX_WAITING_CHECKS,
  MAX_WAITING_DELIVERIES,
  MAX_WAITING_PREVIEWS,
  MIN_NODE_VERSION,
  REQUEST_TIME_LIMIT_MS,
} from "./limits.ts";
import { InvalidRequestError, readKind, runError, type RunKind } from "./protocol.ts";
import { runInOwnProcess, toLine } from "./runProcess.ts";
import { RunQueue } from "./runQueue.ts";
import { findLeftoverObjectProblems, findSeparationProblems } from "./separationCheck.ts";

const SOCKET_PATH = "/run/relayport-user-code-sandbox/sandbox.sock";
/** The runs that can wait, the one that runs, and a few that are being answered. */
const MAX_CONNECTIONS = MAX_WAITING_DELIVERIES + MAX_WAITING_CHECKS + MAX_WAITING_PREVIEWS + 8;

/** More than any request can wait: the relay refuses a longer number. */
const MAX_WAITED_MS = 9_999_999;

type Run = (requestLine: Buffer, signal: AbortSignal) => Promise<string>;

/**
 * Asked after a run that was killed: code that only has to be parsed, and the answer of a
 * container that can still run code.
 */
const CONTAINER_CHECK_REQUEST = Buffer.from('check {"code":"return [1]","contexts":[]}');
const CONTAINER_CHECK_REPLY = '{"results":[]}\n';
/** How the supervisor's answers for a run that it killed, or that was killed, start. */
const KILLED_RUN_REPLY = /^\{"error":\{"code":"(?:crashed|timed_out)"/;

function exitBrokenSupervisor(): void {
  console.error(
    "A run was killed, and so was code that does nothing: exiting, so that the container is " +
      "started again",
  );
  process.exit(1);
}

/**
 * `onBroken` is called when the container can no longer run any code: the kernel kills the
 * process of a run first when memory runs out, whoever used that memory. The run that showed it
 * is then answered `not_started`, which is not a failure of its owner's code.
 */
export function createSupervisor(
  run: Run = runInOwnProcess,
  requestTimeLimitMs = REQUEST_TIME_LIMIT_MS,
  onBroken: () => void = exitBrokenSupervisor,
): Server {
  const queue = new RunQueue({
    delivery: MAX_WAITING_DELIVERIES,
    check: MAX_WAITING_CHECKS,
    preview: MAX_WAITING_PREVIEWS,
  });
  const canStillRunCode = async (): Promise<boolean> =>
    (await run(CONTAINER_CHECK_REQUEST, new AbortController().signal)) === CONTAINER_CHECK_REPLY;

  const server = createServer((socket) => {
    // The relay hangs up when it no longer waits: its run is then dropped or killed.
    const hangUp = new AbortController();
    let takeOutOfQueue: (() => void) | null = null;
    socket.on("close", () => {
      hangUp.abort();
      takeOutOfQueue?.();
    });
    socket.on("error", () => {
      socket.destroy();
    });

    readRequest(socket, requestTimeLimitMs)
      .then((line) => {
        const kind = readKind(line);
        const addedAt = performance.now();
        takeOutOfQueue = queue.add(kind, async () => {
          const startedAt = performance.now();
          const reply = await run(line, hangUp.signal);
          logRun(kind, line.length, reply, performance.now() - startedAt);
          if (KILLED_RUN_REPLY.test(reply) && !(await canStillRunCode())) {
            const notStarted = runError("not_started", "The sandbox can no longer run code");
            socket.end(withWaitedMs(startedAt - addedAt, toLine(notStarted)));
            // The answer first: the relay then knows that the code is not the cause.
            await finished(socket).catch(() => undefined);
            onBroken();
            return;
          }
          socket.end(withWaitedMs(startedAt - addedAt, reply));
        });
        if (!takeOutOfQueue) {
          console.warn(`A ${kind} was refused: too many are waiting`);
          socket.end(withWaitedMs(0, toLine(runError("busy", "Too many runs are waiting"))));
        }
      })
      .catch((error: unknown) => {
        const isInvalid = error instanceof InvalidRequestError;
        console.error("A request was refused:", isInvalid ? error.message : error);
        const message = isInvalid ? error.message : "The request could not be handled";
        socket.end(withWaitedMs(0, toLine(runError("invalid_request", message))));
      });
  });
  server.maxConnections = MAX_CONNECTIONS;
  return server;
}

/** Put the time a request waited for its turn in front of its reply. */
export function withWaitedMs(waitedMs: number, reply: string): string {
  const wholeMs = Number.isFinite(waitedMs)
    ? Math.min(Math.max(Math.round(waitedMs), 0), MAX_WAITED_MS)
    : 0;
  return `${wholeMs} ${reply}`;
}

/** Resolve with the first line the client sends. */
function readRequest(socket: Socket, timeLimitMs: number): Promise<Buffer> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let byteCount = 0;
    const timer = setTimeout(() => {
      stop(new InvalidRequestError("The request did not arrive in time"));
    }, timeLimitMs);
    const stop = (error: InvalidRequestError | null): void => {
      clearTimeout(timer);
      socket.off("data", onData);
      // Keeps reading, so that a client that hangs up is noticed.
      socket.resume();
      if (error) reject(error);
      else resolve(Buffer.concat(chunks));
    };
    const onData = (chunk: Buffer): void => {
      const lineEnd = chunk.indexOf("\n");
      byteCount += lineEnd === -1 ? chunk.length : lineEnd;
      if (byteCount > MAX_REQUEST_BYTES) {
        stop(new InvalidRequestError(`The request is longer than ${MAX_REQUEST_BYTES} bytes`));
        return;
      }
      chunks.push(lineEnd === -1 ? chunk : chunk.subarray(0, lineEnd));
      if (lineEnd !== -1) stop(null);
    };
    socket.on("data", onData);
    socket.once("close", () => {
      clearTimeout(timer);
    });
  });
}

/** Sizes and outcomes only: the code, the cells and the errors belong to the user. */
function logRun(kind: RunKind, byteCount: number, reply: string, durationMs: number): void {
  const outcome = /^\{"error":\{"code":"([a-z_]{1,20})"/.exec(reply)?.[1] ?? "done";
  console.log(
    `${kind} of ${Math.ceil(byteCount / 1024)} KB: ${outcome} in ${Math.round(durationMs)} ms`,
  );
}

/** Why this Node must not run users' code, or null. */
export function findNodeVersionProblem(
  version: string,
  minVersion = MIN_NODE_VERSION,
): string | null {
  const numbers = (text: string): number[] | null =>
    /^v?(\d+)\.(\d+)\.(\d+)/.exec(text)?.slice(1).map(Number) ?? null;
  const [running, needed] = [numbers(version), numbers(minVersion)];
  if (running === null || needed === null) {
    return `The version of Node cannot be read: ${version.slice(0, 20)}`;
  }
  for (const [position, neededNumber] of needed.entries()) {
    const runningNumber = running[position] ?? 0;
    if (runningNumber > neededNumber) return null;
    if (runningNumber < neededNumber) {
      return `Node ${version} is older than ${minVersion}, which fixes a fault that users' code can use`;
    }
  }
  return null;
}

if (import.meta.main) {
  const versionProblem = findNodeVersionProblem(process.version);
  if (versionProblem !== null) {
    console.error(versionProblem);
    console.error("Refusing to start: build the image again from a newer base image");
    process.exit(1);
  }
  // Left by a previous start of this container: the volume outlives it.
  rmSync(SOCKET_PATH, { recursive: true, force: true });
  for (const signal of ["SIGTERM", "SIGINT"] as const) {
    process.on(signal, () => {
      // The container's other processes end with this one.
      process.exit(0);
    });
  }
  // Without the separation, no user's code may run: there is no socket yet.
  const problems = [
    ...(await findSeparationProblems(dirname(SOCKET_PATH))),
    ...findLeftoverObjectProblems(),
  ];
  if (problems.length > 0) {
    for (const problem of problems) console.error(problem);
    console.error("Refusing to start: one user's code could reach the trades of another user");
    process.exit(1);
  }
  const server = createSupervisor();
  server.listen(SOCKET_PATH, () => {
    console.log("The runs are kept apart. Waiting for runs");
  });
}
