/** Runs the user's code for one trade, in an engine made for that trade only. */

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import baseVariant from "@jitl/quickjs-wasmfile-release-sync";
import {
  newQuickJSWASMModuleFromVariant,
  newVariant,
  type QuickJSContext,
} from "quickjs-emscripten-core";

import {
  ENGINE_MEMORY_BYTES,
  ENGINE_STACK_BYTES,
  MAX_CELL_CHARACTERS,
  MAX_CELLS,
  MAX_ERROR_CHARACTERS,
  MAX_FUNCTION_NAME_CHARACTERS,
  MAX_ROW_CHARACTERS,
  MAX_STACK_FRAMES,
  TRADE_TIME_LIMIT_MS,
} from "./limits.ts";
import type { Cell, CodeError, RunError, StackFrame, TradeResult } from "./protocol.ts";

const WASM_PAGE_BYTES = 64 * 1024;
const USER_CODE_FILE_NAME = "userCode.js";
/** The user's code starts on the second line of the function it is put in. */
const LINES_BEFORE_USER_CODE = 1;
/** Longer than any text insideEngine.js can build within the limits. */
const MAX_RESULT_CHARACTERS = 64 * 1024;

const wasmModule = new WebAssembly.Module(
  readFileSync(fileURLToPath(import.meta.resolve("@jitl/quickjs-wasmfile-release-sync/wasm"))),
);
const insideEngineSource = readFileSync(new URL("insideEngine.js", import.meta.url), "utf8");
const limitsJson = JSON.stringify({
  maxCells: MAX_CELLS,
  maxCellCharacters: MAX_CELL_CHARACTERS,
  maxRowCharacters: MAX_ROW_CHARACTERS,
  maxErrorCharacters: MAX_ERROR_CHARACTERS,
});

const TOO_SLOW: CodeError = {
  message: `The code took longer than ${TRADE_TIME_LIMIT_MS} ms for one trade`,
  line: null,
  stack: [],
};
const OUT_OF_MEMORY: CodeError = {
  message: "The code used too much memory, or called itself too many times",
  line: null,
  stack: [],
};

/** What the parser says of code that it cannot read. */
type SyntaxProblem = Pick<RunError, "message" | "line">;

export type EngineResult = TradeResult | { syntaxError: SyntaxProblem };

/**
 * Run `code` with `contextJson` as its `$context`, for one trade. With `null`,
 * only check that the code parses.
 *
 * Nothing here reads a property of a value of the user's: insideEngine.js
 * turns the row, or what the code threw, into one text. The one error read
 * here is the parser's, made before any of the user's code has run.
 */
export async function runInFreshEngine(
  code: string,
  contextJson: string | null,
): Promise<EngineResult | null> {
  const clock = { isOverTime: false };
  try {
    // The memory has a fixed size, and it is what limits the engine.
    // `setMemoryLimit` of quickjs-emscripten 0.32.0 refuses one large
    // allocation but not many smaller ones (its issue 271).
    const pages = ENGINE_MEMORY_BYTES / WASM_PAGE_BYTES;
    const wasmMemory = new WebAssembly.Memory({ initial: pages, maximum: pages });
    const engine = await newQuickJSWASMModuleFromVariant(
      newVariant(baseVariant, { wasmModule, wasmMemory }),
    );
    const runtime = engine.newRuntime();
    runtime.setMaxStackSize(ENGINE_STACK_BYTES);
    const context = runtime.newContext();
    const endsAt = performance.now() + TRADE_TIME_LIMIT_MS;
    runtime.setInterruptHandler(() => {
      clock.isOverTime ||= performance.now() > endsAt;
      return clock.isOverTime;
    });
    // The engine is never disposed: it is dropped as a whole, and disposing
    // one that ran out of memory can fail.
    return runInContext(context, code, contextJson, clock);
  } catch {
    // The engine itself failed, which code that fills the memory can cause.
    return { error: clock.isOverTime ? TOO_SLOW : OUT_OF_MEMORY };
  }
}

function runInContext(
  context: QuickJSContext,
  code: string,
  contextJson: string | null,
  clock: { isOverTime: boolean },
): EngineResult | null {
  const stopped = (): TradeResult => ({ error: clock.isOverTime ? TOO_SLOW : OUT_OF_MEMORY });

  const prepareEngine = context.evalCode(insideEngineSource, "insideEngine.js");
  if (prepareEngine.error) return stopped();
  const buildRow = context.callFunction(
    prepareEngine.value,
    context.undefined,
    context.newString(limitsJson),
    context.newString(contextJson ?? "{}"),
  );
  if (buildRow.error) return stopped();

  const userCodeSource = `(function () {\n${code}\n})`;
  // Compiled and not run: nothing of the user's has run in this engine yet, so
  // this error is the parser's and not a value of the user's.
  const compiled = context.evalCode(userCodeSource, USER_CODE_FILE_NAME, { compileOnly: true });
  if (compiled.error) {
    const [message, stack] = ["message", "stack"].map((name) => {
      const property = context.getProp(compiled.error, name);
      return context.typeof(property) === "string" ? context.getString(property) : "";
    });
    return { syntaxError: describeSyntaxError(message ?? "", stack ?? "", code) };
  }
  if (contextJson === null) return null;

  // Code that closes the function it is put in runs here, before buildRow calls
  // anything. What it throws is a value of the user's: insideEngine.js reads it.
  const userCode = context.evalCode(userCodeSource, USER_CODE_FILE_NAME);
  if (userCode.error && clock.isOverTime) return stopped();
  const result = userCode.error
    ? context.callFunction(buildRow.value, context.undefined, userCode.error, context.true)
    : context.callFunction(buildRow.value, context.undefined, userCode.value, context.false);
  if (result.error || context.typeof(result.value) !== "string") return stopped();
  const text = context.getString(result.value);
  if (text.length > MAX_RESULT_CHARACTERS) return stopped();
  return parseResult(text, code);
}

/** What the parser said about code it could not read, cut like every other error text. */
export function describeSyntaxError(message: string, stack: string, code: string): SyntaxProblem {
  const reason = message || "it is not valid JavaScript";
  return {
    message: `The code cannot be read: ${reason}`.slice(0, MAX_ERROR_CHARACTERS),
    line: findUserLine(stack, code),
  };
}

/**
 * Read the text insideEngine.js built. It is checked again: code that breaks
 * the engine's own memory could put anything there.
 */
export function parseResult(text: string, code: string): TradeResult {
  const parsed: unknown = JSON.parse(text);
  if (typeof parsed !== "object" || parsed === null) return { error: OUT_OF_MEMORY };
  if ("cells" in parsed && isRow(parsed.cells)) return { cells: parsed.cells };
  if ("error" in parsed && typeof parsed.error === "string") {
    const stack = "stack" in parsed && typeof parsed.stack === "string" ? parsed.stack : "";
    return {
      error: {
        message: parsed.error.slice(0, MAX_ERROR_CHARACTERS),
        line: findUserLine(stack, code),
        stack: findUserFrames(stack, code),
      },
    };
  }
  return { error: OUT_OF_MEMORY };
}

function isRow(value: unknown): value is Cell[] {
  if (!Array.isArray(value) || value.length < 1 || value.length > MAX_CELLS) return false;
  let characters = 0;
  for (const cell of value as unknown[]) {
    if (typeof cell === "string") {
      if (cell.length > MAX_CELL_CHARACTERS) return false;
      characters += cell.length;
    } else if (cell !== null && typeof cell !== "number" && typeof cell !== "boolean") {
      return false;
    }
  }
  return characters <= MAX_ROW_CHARACTERS;
}

/** The first line of the user's own code that a stack names, counted as the user sees it. */
function findUserLine(stack: string, code: string): number | null {
  const match = /userCode\.js:(\d{1,6})/.exec(stack);
  return match ? toUserLine(Number(match[1]), code) : null;
}

/**
 * The calls in the user's own code that a stack names, the innermost one first. Those of the
 * engine and of insideEngine.js are left out. The code can write any text as the stack of an
 * error, so the result only holds names of limited length and lines that exist.
 */
function findUserFrames(stack: string, code: string): StackFrame[] {
  const frames: StackFrame[] = [];
  for (const text of stack.split("\n")) {
    const match = /^ {4}at (.*) \(userCode\.js:(\d{1,6})(?::\d{1,6})?\)$/.exec(text);
    if (!match) continue;
    const name = match[1]?.slice(0, MAX_FUNCTION_NAME_CHARACTERS).toWellFormed() ?? "";
    frames.push({
      // The engine writes <anonymous> and <eval> where there is no name.
      functionName: name === "" || name.startsWith("<") ? null : name,
      line: toUserLine(Number(match[2]), code),
    });
    if (frames.length === MAX_STACK_FRAMES) break;
  }
  return frames;
}

/** A line of the function that the user's code is put in, counted as the user sees it. */
function toUserLine(line: number, code: string): number {
  const lineCount = code.split("\n").length;
  return Math.min(Math.max(line - LINES_BEFORE_USER_CODE, 1), lineCount);
}
