import { vi } from "vitest";

import { API_BASE, CSRF_HEADER } from "../api/client";
import type {
  GoogleSheetNotifier,
  Notifier,
  NotifierCreate,
  NotifierListResponse,
  NotifierPatch,
  NotifierTestResult,
  RelayId,
  RelayName,
  RelaySummary,
  SecretStatus,
  WebhookNotifier,
} from "../api/types";
import { FakeGoogle } from "./fakeGoogle";

export const TEST_SIGN_IN_NAME = "admin";
export const TEST_PASSWORD = "test-console-password";

interface Call {
  method: string;
  path: string;
  body: unknown;
  headers: Headers;
}

interface Canned {
  status: number;
  body?: unknown;
  headers?: Record<string, string>;
}

function secretStatus(value: string | null | undefined): SecretStatus {
  if (value === null || value === undefined || value === "") return { isSet: false, hint: null };
  return { isSet: true, hint: value.length >= 16 ? value.slice(-4) : null };
}

/** A stored webhook. */
export function makeNotifier(overrides: Partial<WebhookNotifier> = {}): WebhookNotifier {
  return {
    id: "n1",
    type: "webhook",
    name: "Prod hook",
    enabled: true,
    relays: null,
    settings: {
      url: "https://hooks.example.com/in/path-token-123",
      headerName: null,
    },
    secrets: {
      secret: { isSet: true, hint: "a3f9" },
      headerValue: { isSet: false, hint: null },
    },
    createdAt: "2026-01-01T00:00:00Z",
    updatedAt: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

/** A stored Google Sheet notifier. */
export function makeGoogleSheetNotifier(
  overrides: Partial<GoogleSheetNotifier> = {},
): GoogleSheetNotifier {
  return {
    id: "s1",
    type: "google_sheet",
    name: "Journal",
    enabled: true,
    relays: null,
    settings: {
      connectionId: "connection-1",
      fileId: "file-1",
      fileName: "Trades 2026",
      tabId: 0,
      tabName: "Journal tab",
      sandboxCode: "return [[trade.symbol]];",
      keepUnsentDays: 30,
    },
    lastProblem: null,
    waitingTradeCount: 0,
    createdAt: "2026-01-01T00:00:00Z",
    updatedAt: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

/** A relay defined in env: its env name is its id, its broker and its name. */
export function envRelay(name: RelayName): RelaySummary {
  return { id: name, broker: name, name };
}

/**
 * An in-memory stand-in for the console API, installed over `fetch`.
 *
 * It follows the real API's rules that the UI depends on (session required,
 * CSRF header on state-changing requests, write-only secrets, patch
 * semantics), so a flow test exercises the UI against the same contract.
 */
export class FakeApi {
  notifiers: Notifier[];
  relays: RelaySummary[];
  /** Notifier id → delivery summary; null = the delivery records are unreadable. */
  deliverySummaries: NotifierListResponse["deliverySummaries"] = {};
  debugOverrideActive = false;
  readonly google = new FakeGoogle();
  signedIn: boolean;
  /** When true every request fails at the network level. */
  offline = false;
  testResult: NotifierTestResult = {
    ok: true,
    detail: "Delivered",
    durationMs: 42,
  };
  readonly calls: Call[] = [];
  private readonly canned = new Map<string, Canned>();
  private nextId = 100;

  constructor(
    options: {
      notifiers?: Notifier[];
      relays?: RelaySummary[];
      signedIn?: boolean;
    } = {},
  ) {
    this.notifiers = options.notifiers ?? [makeNotifier()];
    this.relays = options.relays ?? [envRelay("ibkr")];
    this.signedIn = options.signedIn ?? true;
  }

  /** Answer the next matching request (e.g. "POST /notifiers") with this instead. */
  respondOnce(route: string, canned: Canned): void {
    this.canned.set(route, canned);
  }

  /** Requests made so far to one route, e.g. "PATCH /notifiers/n1". */
  callsTo(route: string): Call[] {
    return this.calls.filter((call) => `${call.method} ${call.path}` === route);
  }

  readonly fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    await Promise.resolve();
    if (this.offline) throw new TypeError("Failed to fetch");

    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (!url.startsWith(`${API_BASE}/`)) throw new Error(`Unexpected request to ${url}`);
    const path = url.slice(API_BASE.length);
    const method = init?.method ?? "GET";
    const headers = new Headers(init?.headers);
    const body: unknown = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    this.calls.push({ method, path, body, headers });

    const route = `${method} ${path}`;
    const canned = this.canned.get(route);
    if (canned !== undefined) {
      this.canned.delete(route);
      if (canned.body === undefined) return new Response(null, { status: canned.status });
      return json(canned.status, canned.body, canned.headers);
    }
    return this.handle(method, path, body, headers);
  };

  private handle(method: string, path: string, body: unknown, headers: Headers): Response {
    if (method !== "GET" && !headers.has(CSRF_HEADER)) {
      return json(403, { error: `Missing ${CSRF_HEADER} header` });
    }
    if (method === "POST" && path === "/session") {
      const login = body as { signInName?: unknown; password?: unknown } | undefined;
      // As the real API: the name is compared without regard to case, and
      // a wrong name and a wrong password get the same answer.
      const signInName =
        typeof login?.signInName === "string" ? login.signInName.trim().toLowerCase() : null;
      if (signInName !== TEST_SIGN_IN_NAME || login?.password !== TEST_PASSWORD) {
        return json(401, { error: "Invalid user name or password" });
      }
      this.signedIn = true;
      return this.session();
    }
    if (!this.signedIn) return json(401, { error: "Not signed in" });

    if (path === "/session") {
      if (method === "GET") return this.session();
      this.signedIn = false;
      return new Response(null, { status: 204 });
    }
    if (method === "GET" && path === "/relays") {
      return json(200, { relays: this.relays });
    }
    const googleAnswer = this.google.handle(method, path, body, this.notifiers);
    if (googleAnswer !== null) {
      return googleAnswer.body === undefined
        ? new Response(null, { status: googleAnswer.status })
        : json(googleAnswer.status, googleAnswer.body);
    }
    if (path === "/notifiers") {
      if (method === "GET") {
        const list: NotifierListResponse = {
          notifiers: this.notifiers,
          deliverySummaries: this.deliverySummaries,
          availableTypes: this.google.isSetUp ? ["webhook", "google_sheet"] : ["webhook"],
          debugOverrideActive: this.debugOverrideActive,
        };
        return json(200, list);
      }
      const payload = body as NotifierCreate;
      const unknown = this.findUnknownRelays(payload.relays, []);
      if (unknown !== null) return json(400, { error: "Invalid request", fields: unknown });
      const created = this.create(payload);
      this.notifiers = [...this.notifiers, created];
      return json(201, created);
    }
    if (method === "POST" && path === "/notifiers/test") return json(200, this.testResult);

    const match = /^\/notifiers\/([^/]+)(\/test)?$/.exec(path);
    const id = match?.[1];
    const existing = this.notifiers.find((notifier) => notifier.id === id);
    if (match === null || existing === undefined) return json(404, { error: "Notifier not found" });

    // As the real API: a patch, also one applied for a test only, names the
    // type of the stored notifier.
    const isPatch = method === "PATCH" || (match[2] !== undefined && body !== undefined);
    if (isPatch && (body as Partial<NotifierPatch>).type !== existing.type) {
      return json(400, { error: "Invalid request", fields: { type: "Field required" } });
    }
    if (match[2] !== undefined) return json(200, this.testResult);
    if (method === "GET") return json(200, existing);
    if (method === "DELETE") {
      this.notifiers = this.notifiers.filter((notifier) => notifier.id !== id);
      return new Response(null, { status: 204 });
    }
    const patch = body as NotifierPatch;
    if ("relays" in patch) {
      const unknown = this.findUnknownRelays(patch.relays ?? null, existing.relays ?? []);
      if (unknown !== null) return json(400, { error: "Invalid request", fields: unknown });
    }
    const updated = this.patch(existing, patch);
    this.notifiers = this.notifiers.map((notifier) => (notifier.id === id ? updated : notifier));
    return json(200, updated);
  }

  /**
   * As the real API: a scope may only name relays the instance runs. A relay
   * the notifier is already scoped to may stay, even when it no longer runs.
   */
  private findUnknownRelays(
    scope: readonly RelayId[] | null,
    alreadyInScope: readonly RelayId[],
  ): Record<string, string> | null {
    const fields: Record<string, string> = {};
    (scope ?? []).forEach((id, position) => {
      const isRunning = this.relays.some((relay) => relay.id === id);
      if (!isRunning && !alreadyInScope.includes(id))
        fields[`relays.${position}`] = "Unknown relay";
    });
    return Object.keys(fields).length === 0 ? null : fields;
  }

  private session(): Response {
    return json(200, {
      authenticated: true,
      userId: "user-1",
      expiresAt: "2099-01-01T00:00:00Z",
    });
  }

  private create(payload: NotifierCreate): Notifier {
    if (payload.type !== "webhook") throw new Error("The console only adds webhooks");
    const id = `n${this.nextId}`;
    this.nextId += 1;
    return {
      id,
      type: payload.type,
      name: payload.name,
      enabled: payload.enabled,
      relays: payload.relays,
      settings: payload.settings,
      secrets: {
        secret: secretStatus(payload.secrets.secret),
        headerValue: secretStatus(payload.secrets.headerValue),
      },
      createdAt: "2026-02-02T00:00:00Z",
      updatedAt: "2026-02-02T00:00:00Z",
    };
  }

  private patch(existing: Notifier, patch: NotifierPatch): Notifier {
    const shared = {
      name: patch.name ?? existing.name,
      enabled: patch.enabled ?? existing.enabled,
      relays: "relays" in patch ? (patch.relays ?? null) : existing.relays,
      updatedAt: "2026-03-03T00:00:00Z",
    };
    if (existing.type === "google_sheet") {
      if (patch.settings !== undefined) throw new Error("The console does not edit a Google Sheet");
      return { ...existing, ...shared };
    }
    if (patch.type !== "webhook") throw new Error("The type of a notifier never changes");
    const secrets = { ...existing.secrets };
    if (patch.secrets?.secret !== undefined) secrets.secret = secretStatus(patch.secrets.secret);
    if (patch.secrets !== undefined && "headerValue" in patch.secrets) {
      secrets.headerValue = secretStatus(patch.secrets.headerValue);
    }
    return {
      ...existing,
      ...shared,
      settings: patch.settings ?? existing.settings,
      secrets,
    };
  }
}

/** Install a fake console API over `fetch` for the current test. */
export function installFakeApi(options?: ConstructorParameters<typeof FakeApi>[0]): FakeApi {
  const api = new FakeApi(options);
  vi.stubGlobal("fetch", api.fetch);
  return api;
}
