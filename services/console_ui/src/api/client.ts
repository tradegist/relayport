import type { ConsoleErrorResponse } from "./types";

// Must match CONSOLE_API_PREFIX in services/relay_core/console/api.py and CSRF_HEADER in
// services/relay_core/console/auth/middleware.py.
export const API_BASE = "/console/api";
export const CSRF_HEADER = "X-RelayPort-Console";

type Method = "GET" | "POST" | "PATCH" | "DELETE";

/** A console API call that did not succeed. `status` 0 means no response at all. */
export class ApiError extends Error {
  readonly status: number;
  /** Validation errors keyed by field path, e.g. `settings.url`. */
  readonly fields: Readonly<Record<string, string>>;
  /** Seconds to wait before retrying, when the server said so (429). */
  readonly retryAfterS: number | null;

  constructor(
    status: number,
    message: string,
    options: {
      fields?: Record<string, string>;
      retryAfterS?: number | null;
    } = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.fields = options.fields ?? {};
    this.retryAfterS = options.retryAfterS ?? null;
  }
}

function isErrorBody(value: unknown): value is ConsoleErrorResponse {
  return (
    typeof value === "object" &&
    value !== null &&
    "error" in value &&
    typeof value.error === "string"
  );
}

function parseRetryAfter(header: string | null): number | null {
  if (header === null) return null;
  const seconds = Number.parseInt(header, 10);
  return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
}

/**
 * Message for a non-2xx response whose body is not the console's error JSON.
 * That is what a proxy in front of the relay answers when the relay is down.
 */
function fallbackMessage(status: number): string {
  if (status === 502 || status === 503 || status === 504) {
    return `RelayPort is not responding (HTTP ${status}). It may be restarting — try again in a moment.`;
  }
  if (status === 404) {
    return "The console API was not found (HTTP 404). Check that WEB_CONSOLE_ENABLED is on.";
  }
  return `The request failed (HTTP ${status}).`;
}

async function errorFromResponse(response: Response): Promise<ApiError> {
  const retryAfterS = parseRetryAfter(response.headers.get("Retry-After"));
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    body = undefined;
  }
  if (isErrorBody(body)) {
    return new ApiError(response.status, body.error, {
      fields: body.fields ?? undefined,
      retryAfterS,
    });
  }
  return new ApiError(response.status, fallbackMessage(response.status), {
    retryAfterS,
  });
}

/**
 * Call the console API. Resolves with the parsed JSON body (`undefined` for
 * 204) and rejects with an `ApiError` for everything else, so callers handle
 * one error type.
 */
export async function apiRequest<T>(method: Method, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  // The API rejects a state-changing request without this header (CSRF).
  if (method !== "GET") headers[CSRF_HEADER] = "1";
  if (body !== undefined) headers["Content-Type"] = "application/json";

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "Could not reach RelayPort. Check your connection and try again.");
  }

  if (!response.ok) throw await errorFromResponse(response);
  if (response.status === 204) return undefined as T;
  try {
    return (await response.json()) as T;
  } catch {
    throw new ApiError(response.status, "RelayPort sent a response the console could not read.");
  }
}

export function isApiError(error: unknown): error is ApiError {
  return error instanceof ApiError;
}

/** "in 40 seconds", "in 3 minutes". */
function describeWait(seconds: number): string {
  const isShort = seconds < 90;
  const count = isShort ? seconds : Math.ceil(seconds / 60);
  return `in ${count} ${isShort ? "second" : "minute"}${count === 1 ? "" : "s"}`;
}

/**
 * `errorMessage`, with when to try again if the server said so. For an answer
 * to a limit: how long to wait is not in its text.
 */
export function errorMessageWithWait(error: unknown): string {
  const message = errorMessage(error);
  if (!isApiError(error) || error.retryAfterS === null) return message;
  const sentence = message.endsWith(".") ? message : `${message}.`;
  return `${sentence} You can try again ${describeWait(error.retryAfterS)}.`;
}

/** A message fit to show the operator, whatever was thrown. */
export function errorMessage(error: unknown): string {
  return isApiError(error)
    ? error.message
    : "Something went wrong in the console. Reload the page.";
}
