/**
 * Every limit of the user code sandbox. The relay's client repeats the ones it
 * checks (services/relay_core/user_code_sandbox/limits.py): neither side trusts
 * the other.
 */

/** The relay sends at most this many trades in one run. */
export const MAX_TRADES = 25;
export const MAX_CODE_BYTES = 10 * 1024;
/** The whole line, the line break not counted. */
export const MAX_REQUEST_BYTES = 1024 * 1024;
export const MAX_REPLY_BYTES = 1024 * 1024;

export const MAX_CELLS = 50;
/** Text is counted in UTF-16 units, as `length` does in JavaScript. */
export const MAX_CELL_CHARACTERS = 1_000;
export const MAX_ROW_CHARACTERS = 5_000;
export const MAX_ERROR_CHARACTERS = 500;
/** The calls that led to an error, the innermost ones. */
export const MAX_STACK_FRAMES = 10;
export const MAX_FUNCTION_NAME_CHARACTERS = 100;

/** For one trade. The engine only looks at the clock now and then, so it can take longer. */
export const TRADE_TIME_LIMIT_MS = 300;
/** For one run, from the start of its process. The process is then killed. */
export const RUN_TIME_LIMIT_MS = 10_000;
/** How long a killed process may take to be gone before the supervisor gives up. */
export const KILL_GRACE_MS = 2_000;
/** For a client to send its request once connected. */
export const REQUEST_TIME_LIMIT_MS = 5_000;

/** For the check at start that Linux keeps the runs apart. */
export const SEPARATION_CHECK_TIME_LIMIT_MS = 20_000;

export const ENGINE_MEMORY_BYTES = 16 * 1024 * 1024;
export const ENGINE_STACK_BYTES = 256 * 1024;

/** Runs that wait for their turn. One more is answered `busy`. */
export const MAX_WAITING_DELIVERIES = 8;
export const MAX_WAITING_CHECKS = 4;
export const MAX_WAITING_PREVIEWS = 4;

/**
 * The supervisor refuses to start on an older Node. A run calls `JSON.parse` on text that comes
 * out of the engine, and that function leaves corrupted memory behind in Node 26 up to 26.15.0
 * (CVE-2026-143945). The Dockerfile names a version that is at least this one.
 */
export const MIN_NODE_VERSION = "26.15.1";
