/**
 * What goes over the socket: one line each way, then the connection is closed.
 * A request is its kind, a space and JSON; a reply is JSON. The relay's side is
 * services/relay_core/user_code_sandbox/.
 *
 * The kind is outside the JSON because it is all the supervisor reads. The rest
 * comes from users and brokers, and is only read in the process of the run.
 */

import { MAX_CODE_BYTES, MAX_TRADES } from "./limits.ts";

/**
 * `check` only asks whether the code parses: it has no contexts. It is a kind of its own so that
 * a save does not wait behind the previews of other users.
 */
export type RunKind = "delivery" | "check" | "preview";

export interface RunRequest {
  kind: RunKind;
  /** The body of a function that returns the cells of one row. */
  code: string;
  /**
   * What the code reads as `$context`, one for each trade it runs for. Empty: only check that
   * the code parses.
   */
  contexts: Record<string, unknown>[];
}

export type Cell = string | number | boolean | null;

/** One call in the user's code. */
export interface StackFrame {
  /** Null for a function without a name, and for the code itself. */
  functionName: string | null;
  line: number;
}

export interface CodeError {
  message: string;
  /** The line of the user's code, when known. */
  line: number | null;
  /** The calls in the user's code that led to the error, the innermost one first. */
  stack: StackFrame[];
}

export type TradeResult = { cells: Cell[] } | { error: CodeError };

/**
 * `invalid_request`, `not_started` and `busy` say that the code did not run:
 * the relay reports those as a failure of the container, the others as a
 * failure of the user's code. The process of a run says `syntax_error` and
 * `invalid_request` only: the supervisor gives the others, and replaces a
 * run's answer that claims one of them (runProcess.ts).
 */
export type RunErrorCode =
  "invalid_request" | "syntax_error" | "timed_out" | "crashed" | "not_started" | "busy";

export interface RunError {
  code: RunErrorCode;
  message: string;
  line: number | null;
}

/** `results` is in the order of the contexts. A delivery stops at its first error. */
export type RunReply = { results: TradeResult[] } | { error: RunError };

export function runError(
  code: RunErrorCode,
  message: string,
  line: number | null = null,
): { error: RunError } {
  return { error: { code, message, line } };
}

export class InvalidRequestError extends Error {}

/** Reads nothing after the kind. */
export function readKind(line: Buffer): RunKind {
  const kind = /^(delivery|check|preview) /.exec(line.toString("latin1", 0, 9))?.[1];
  if (!kind) {
    throw new InvalidRequestError("The request must start with delivery, check or preview");
  }
  return kind as RunKind;
}

export function parseRequest(line: Buffer): RunRequest {
  const kind = readKind(line);
  let request: unknown;
  try {
    request = JSON.parse(line.toString("utf8", kind.length + 1));
  } catch {
    throw new InvalidRequestError("The request is not JSON");
  }
  if (typeof request !== "object" || request === null) {
    throw new InvalidRequestError("The request is not an object");
  }
  const { code, contexts } = request as Record<string, unknown>;
  if (typeof code !== "string") throw new InvalidRequestError("code must be text");
  if (Buffer.byteLength(code) > MAX_CODE_BYTES) {
    throw new InvalidRequestError(`code is longer than ${MAX_CODE_BYTES} bytes`);
  }
  // The engine's text functions stop at this character: the rest of the code would be ignored.
  if (code.includes("\0")) throw new InvalidRequestError("code contains a NUL character");
  if (!Array.isArray(contexts) || contexts.length > MAX_TRADES || !contexts.every(isPlainObject)) {
    throw new InvalidRequestError(`contexts must be a list of at most ${MAX_TRADES} objects`);
  }
  // A check has its turn before the previews because it runs nothing.
  if (kind === "check" && contexts.length > 0) {
    throw new InvalidRequestError("a check has no contexts");
  }
  return { kind, code, contexts };
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
