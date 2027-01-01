import { vi } from "vitest";

import { API_BASE, CSRF_HEADER } from "../api/client";
import type {
  GoogleFileSheetsResponse,
  GoogleSheetNotifier,
  Notifier,
  NotifierCreate,
  NotifierListResponse,
  NotifierPatch,
  NotifierTestResult,
  PreviewTradesResponse,
  RelayId,
  RelayName,
  RelaySummary,
  SandboxCodePreviewRequest,
  SandboxCodePreviewResponse,
  SecretStatus,
  UserCodeContext,
  WebhookNotifier,
} from "../api/types";
import { FakeGoogle } from "./fakeGoogle";

const NAME_IN_USE = {
  error: "Invalid request",
  fields: { name: "Another notifier of this type has this name" },
};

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
      sheetId: 0,
      sheetName: "Journal sheet",
      sandboxCode: "return [[trade.symbol]];",
      keepUnsentDays: 30,
      saveLastCodeError: true,
    },
    turnedOnAt: "2026-01-01T00:00:00Z",
    lastProblem: null,
    lastCodeError: null,
    waitingTradeCount: 0,
    limitWait: null,
    pausedByRelayPort: null,
    pausesAt: null,
    createdAt: "2026-01-01T00:00:00Z",
    updatedAt: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

/** What the code reads for one trade. */
export function makeContext(
  trade: Partial<UserCodeContext["trade"]> = {},
  relay: UserCodeContext["relay"] = { id: "ibkr", broker: "ibkr" },
): UserCodeContext {
  return {
    trade: {
      orderId: "order-1",
      symbol: "ACME",
      assetClass: "equity",
      side: "buy",
      orderType: "limit",
      price: 100.5,
      volume: 10,
      cost: -1005,
      fee: 1,
      fillCount: 1,
      execIds: ["exec-1"],
      timestamp: "2026-01-05T10:30:00",
      source: "flex",
      currency: "USD",
      option: null,
      fxRate: null,
      fxRateBase: null,
      fxRateSource: null,
      raw: { accountId: "UXXXXXXX" },
      ...trade,
    },
    relay,
  };
}

function makeSamples(): PreviewTradesResponse["samples"] {
  return [
    { name: "stock_buy", context: makeContext() },
    {
      name: "crypto",
      context: makeContext(
        {
          symbol: "BTC/EUR",
          assetClass: "crypto",
          source: "ws_execution",
          raw: { ordertype: "x" },
        },
        { id: "kraken", broker: "kraken" },
      ),
    },
  ];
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
  userId = "user-1";
  /** By relay id: what is kept of its trades. A relay that is not here keeps none yet. */
  latestTrades: Record<string, PreviewTradesResponse["relays"][number]["latestTrades"]> = {};
  relaysKeepingNone = new Set<RelayId>();
  samples = makeSamples();
  /** What a preview answers. By default one row with the symbol for each trade. */
  runCode: (code: string) => Partial<SandboxCodePreviewResponse> | null = () => null;
  /** When true every request fails at the network level. */
  offline = false;
  testResult: NotifierTestResult = {
    ok: true,
    detail: "Delivered",
    durationMs: 42,
  };
  /**
   * What a try of the waiting trades changes on a Google Sheet notifier, as its
   * answer shows it. Nothing by default: the try shows no outcome in time.
   */
  outcomeOfTry: Partial<
    Pick<GoogleSheetNotifier, "lastProblem" | "waitingTradeCount" | "limitWait" | "pausesAt">
  > = {};
  readonly calls: Call[] = [];
  private readonly canned = new Map<string, Canned>();
  private readonly held = new Map<string, Promise<void>>();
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

  /** Keep the next matching request waiting until the returned function is called. */
  holdOnce(route: string): () => void {
    let release = (): void => undefined;
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    this.held.set(route, released);
    return release;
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
    const held = this.held.get(route);
    this.held.delete(route);
    await held;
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
      if (googleAnswer.status === 200 && path.endsWith("/files/get-sheets")) {
        this.storeNamesOfFile(googleAnswer.body as GoogleFileSheetsResponse);
      }
      return googleAnswer.body === undefined
        ? new Response(null, { status: googleAnswer.status })
        : json(googleAnswer.status, googleAnswer.body);
    }
    if (method === "GET" && path === "/sandbox-code/preview-trades") {
      return json(200, this.previewTrades());
    }
    if (method === "POST" && path === "/sandbox-code/preview") {
      return json(200, this.preview(body as SandboxCodePreviewRequest));
    }
    const relayId = /^\/relays\/([^/]+)$/.exec(path)?.[1];
    if (method === "PATCH" && relayId !== undefined) {
      const { keepsLatestTrade } = body as { keepsLatestTrade: boolean };
      if (keepsLatestTrade) {
        this.relaysKeepingNone.delete(relayId);
      } else {
        this.relaysKeepingNone.add(relayId);
        this.latestTrades[relayId] = [];
      }
      return json(200, { id: relayId, keepsLatestTrade });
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
      if (this.isNameInUse(payload.name, payload.type, null)) return json(400, NAME_IN_USE);
      const created = this.create(payload);
      this.notifiers = [...this.notifiers, created];
      return json(201, created);
    }
    if (method === "POST" && path === "/notifiers/test") return json(200, this.testResult);

    const triedId = /^\/notifiers\/([^/]+)\/try-waiting-trades$/.exec(path)?.[1];
    if (method === "POST" && triedId !== undefined) {
      const tried = this.notifiers.find((notifier) => notifier.id === triedId);
      if (tried === undefined) return json(404, { error: "Notifier not found" });
      // As the real API: only a notifier that keeps trades waiting can be asked.
      if (tried.type !== "google_sheet") {
        return json(400, { error: "This type of notifier keeps no trades waiting" });
      }
      const after = { ...tried, ...this.outcomeOfTry };
      this.notifiers = this.notifiers.map((notifier) => (notifier === tried ? after : notifier));
      return json(200, after);
    }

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
    if (
      patch.name != null &&
      patch.name !== existing.name &&
      this.isNameInUse(patch.name, existing.type, existing.id)
    ) {
      return json(400, NAME_IN_USE);
    }
    const updated = this.patch(existing, patch);
    this.notifiers = this.notifiers.map((notifier) => (notifier.id === id ? updated : notifier));
    return json(200, updated);
  }

  /**
   * As the real API: a new name must not be the one of another notifier of
   * the same type, whatever its capitals.
   */
  private isNameInUse(name: string, type: Notifier["type"], notifierId: string | null): boolean {
    const nameKey = name.trim().toLowerCase();
    return this.notifiers.some(
      (other) =>
        other.id !== notifierId &&
        other.type === type &&
        other.name.trim().toLowerCase() === nameKey,
    );
  }

  /**
   * As the real API: when the sheets of a file are read, the notifiers that
   * write to it get the names Google gives now.
   */
  private storeNamesOfFile({ spreadsheet, sheets }: GoogleFileSheetsResponse): void {
    this.notifiers = this.notifiers.map((notifier) => {
      if (notifier.type !== "google_sheet" || notifier.settings.fileId !== spreadsheet.id) {
        return notifier;
      }
      const sheet = sheets.find((item) => item.id === notifier.settings.sheetId);
      return {
        ...notifier,
        settings: {
          ...notifier.settings,
          fileName: spreadsheet.name,
          sheetName: sheet?.title ?? notifier.settings.sheetName,
        },
      };
    });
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
      userId: this.userId,
      expiresAt: "2099-01-01T00:00:00Z",
    });
  }

  private previewTrades(): PreviewTradesResponse {
    return {
      relays: this.relays.map((relay) => ({
        relayId: relay.id,
        broker: relay.broker,
        keepsLatestTrade: !this.relaysKeepingNone.has(relay.id),
        latestTrades: this.latestTrades[relay.id] ?? [],
      })),
      samples: this.samples,
    };
  }

  private preview({ sandboxCode, relays }: SandboxCodePreviewRequest): SandboxCodePreviewResponse {
    const describe = ({ trade, relay }: UserCodeContext) => ({
      relayId: relay.id,
      broker: relay.broker,
      source: trade.source,
      symbol: trade.symbol,
      timestamp: trade.timestamp,
      fillCount: trade.fillCount,
    });
    const chosen = this.previewTrades().relays.filter(
      (relay) => relays === null || relays.includes(relay.relayId),
    );
    const answer: SandboxCodePreviewResponse = {
      // As the real API: the samples first.
      results: [
        ...this.samples.map(({ name, context }) => ({
          trade: { ...describe(context), sampleName: name, isMadeUp: false },
          cells: [context.trade.symbol],
          error: null,
        })),
        ...chosen
          .flatMap((relay) => relay.latestTrades)
          .map(({ context, isMadeUp }) => ({
            trade: { ...describe(context), sampleName: null, isMadeUp },
            cells: [context.trade.symbol],
            error: null,
          })),
      ],
      error: null,
      leftOutTradeCount: 0,
    };
    return { ...answer, ...this.runCode(sandboxCode) };
  }

  /** As the real API: the names of the file and the sheet are Google's, never the browser's. */
  private toSheetSettings(
    choice: GoogleSheetNotifier["settings"],
  ): GoogleSheetNotifier["settings"] {
    const {
      connectionId,
      fileId,
      sheetId,
      sandboxCode,
      keepUnsentDays,
      saveLastCodeError,
      ...unknown
    } = choice;
    if (Object.keys(unknown).length > 0) throw new Error("The API refuses fields it does not know");
    const sheetName = this.google.sheets.find((sheet) => sheet.id === sheetId)?.title ?? "";
    return {
      connectionId,
      fileId,
      sheetId,
      sandboxCode,
      keepUnsentDays,
      saveLastCodeError,
      fileName: "Trades 2026",
      sheetName,
    };
  }

  private create(payload: NotifierCreate): Notifier {
    const id = `n${this.nextId}`;
    this.nextId += 1;
    if (payload.type === "google_sheet") {
      return {
        ...makeGoogleSheetNotifier(),
        id,
        name: payload.name,
        enabled: payload.enabled,
        relays: payload.relays,
        settings: this.toSheetSettings(payload.settings as GoogleSheetNotifier["settings"]),
      };
    }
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
      const settings =
        patch.type === "google_sheet" && patch.settings !== undefined
          ? this.toSheetSettings(patch.settings as GoogleSheetNotifier["settings"])
          : existing.settings;
      // Only turning it on ends a pause by RelayPort, the time of one to come and the
      // problem from before.
      const isTurnedOn = shared.enabled && !existing.enabled;
      return {
        ...existing,
        ...shared,
        settings,
        turnedOnAt: isTurnedOn ? shared.updatedAt : existing.turnedOnAt,
        lastProblem: isTurnedOn ? null : existing.lastProblem,
        pausedByRelayPort: isTurnedOn ? null : existing.pausedByRelayPort,
        pausesAt: shared.enabled && !isTurnedOn ? existing.pausesAt : null,
      };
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
