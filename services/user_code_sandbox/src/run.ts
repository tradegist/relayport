/**
 * One run: the process the supervisor starts for one request and that ends
 * with it. Reads the request on stdin and writes the reply on stdout.
 */

import { runInFreshEngine } from "./engine.ts";
import {
  InvalidRequestError,
  parseRequest,
  runError,
  type RunReply,
  type RunRequest,
} from "./protocol.ts";

export async function runUserCode({ kind, code, contexts }: RunRequest): Promise<RunReply> {
  const collectGarbage = globalThis.gc;
  if (!collectGarbage) throw new Error("A run needs Node's --expose-gc");
  const results = [];
  // Without a trade, the code is parsed once and not called.
  const inputs =
    contexts.length === 0 ? [null] : contexts.map((context) => JSON.stringify(context));
  for (const input of inputs) {
    const result = await runInFreshEngine(code, input);
    // An engine's memory is only given back by a collection. Without this,
    // those of a whole run can be in memory at the same time.
    collectGarbage();
    if (result === null) continue;
    if ("syntaxError" in result) {
      return runError("syntax_error", result.syntaxError.message, result.syntaxError.line);
    }
    if (input === null && "error" in result) {
      return runError("syntax_error", result.error.message, result.error.line);
    }
    results.push(result);
    // Nothing of a delivery is written when one of its trades fails.
    if (kind === "delivery" && "error" in result) break;
  }
  return { results };
}

export async function answerRequest(line: Buffer): Promise<RunReply> {
  let request: RunRequest;
  try {
    request = parseRequest(line);
  } catch (error) {
    if (error instanceof InvalidRequestError) return runError("invalid_request", error.message);
    throw error;
  }
  return runUserCode(request);
}

if (import.meta.main) {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) chunks.push(chunk as Buffer);
  const reply = await answerRequest(Buffer.concat(chunks));
  process.stdout.write(`${JSON.stringify(reply)}\n`);
}
