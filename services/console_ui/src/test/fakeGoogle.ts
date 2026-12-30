import { vi } from "vitest";

import type {
  GoogleAccount,
  GoogleFileListResponse,
  GoogleFileProblem,
  GoogleListedFile,
  GoogleSignInComplete,
  GoogleSignInRequest,
  GoogleSignInResult,
  GoogleFileSheet,
  Notifier,
} from "../api/types";
import { GOOGLE_RETURN_PATH, takeGoogleReturn } from "../googleAccounts/signIn/googleReturn";
import type { ReturnVisit } from "../googleAccounts/signIn/returnVisit";
import { startReturnVisit } from "../googleAccounts/signIn/returnVisit";

/** In every `code` and `state` of the fake: none may be shown, sent on or kept. */
export const SECRET_MARK = "SECRET";

export const ACCESS_ENDED = "RelayPort no longer has access to this Google account. Reconnect it";
const SIGN_IN_NOT_VALID = "This Google sign-in is no longer valid. Start it again";

export function makeGoogleAccount(overrides: Partial<GoogleAccount> = {}): GoogleAccount {
  return {
    id: "connection-1",
    email: "person@example.com",
    createdAt: "2026-01-01T00:00:00Z",
    connectedAt: "2026-01-01T00:00:00Z",
    endedAt: null,
    notifiers: [],
    ...overrides,
  };
}

export interface FakeAnswer {
  status: number;
  body?: unknown;
}

/** The Google part of the fake console API: accounts, and sign-ins that are valid once. */
export class FakeGoogle {
  accounts: Omit<GoogleAccount, "notifiers">[] = [];
  /** The email address the user signs in with at Google. */
  signsInAs = "person@example.com";
  /** What the next reconnection finds about the files of the account. */
  fileProblems: GoogleFileProblem[] = [];
  isSetUp = true;
  /** What Google lists for each account, by connection id. A picked file is added. */
  files: Record<string, GoogleListedFile[]> = {};
  /** The sheets of a file, by its id, when they are not `sheets`. */
  sheetsOfFile: Record<string, GoogleFileSheet[]> = {};
  /** The sheets of every other file. */
  sheets: GoogleFileSheet[] = [
    { id: 0, title: "Journal sheet", isHidden: false, isProtected: false },
    { id: 7, title: "Fills", isHidden: false, isProtected: false },
  ];
  private readonly pending = new Map<string, GoogleSignInRequest>();
  private attemptCount = 0;

  /** Null for a path that is not Google's. */
  handle(
    method: string,
    path: string,
    body: unknown,
    notifiers: readonly Notifier[],
  ): FakeAnswer | null {
    if (method === "GET" && path === "/google/connections") {
      return {
        status: 200,
        body: { connections: this.accounts.map((item) => this.withNotifiers(item, notifiers)) },
      };
    }
    if (method === "GET" && path === "/google/files") {
      const listed: GoogleFileListResponse = {
        accounts: this.accounts
          .filter((item) => item.endedAt === null)
          .map(({ id, email }) => ({
            connectionId: id,
            email,
            files: this.files[id] ?? [],
            isComplete: true,
            error: null,
          })),
      };
      return { status: 200, body: listed };
    }
    if (method === "POST" && path === "/google/sign-in") {
      return this.start(body as GoogleSignInRequest);
    }
    if (method === "POST" && path === "/google/sign-in/complete") {
      return this.complete(body as GoogleSignInComplete, notifiers);
    }
    const sheetsOf = /^\/google\/connections\/([^/]+)\/files\/get-sheets$/.exec(path)?.[1];
    if (method === "POST" && sheetsOf !== undefined) {
      const account = this.accounts.find((item) => item.id === sheetsOf);
      if (account === undefined)
        return { status: 404, body: { error: "Google account not found" } };
      if (account.endedAt !== null) return { status: 409, body: { error: ACCESS_ENDED } };
      const { fileId } = body as { fileId: string };
      return {
        status: 200,
        body: {
          spreadsheet: { id: fileId, name: "Trades 2026" },
          sheets: this.sheetsOfFile[fileId] ?? this.sheets,
        },
      };
    }
    const connectionId = /^\/google\/connections\/([^/]+)$/.exec(path)?.[1];
    if (method === "DELETE" && connectionId !== undefined) {
      if (!this.accounts.some((item) => item.id === connectionId)) {
        return { status: 404, body: { error: "Google account not found" } };
      }
      this.accounts = this.accounts.filter((item) => item.id !== connectionId);
      return { status: 204 };
    }
    return null;
  }

  private withNotifiers(
    account: Omit<GoogleAccount, "notifiers">,
    notifiers: readonly Notifier[],
  ): GoogleAccount {
    return {
      ...account,
      notifiers: notifiers
        .filter((item) => item.type === "google_sheet" && item.settings.connectionId === account.id)
        .map(({ id, name }) => ({ id, name })),
    };
  }

  private start(request: GoogleSignInRequest): FakeAnswer {
    if (!this.isSetUp) {
      return { status: 409, body: { error: "Google is not set up on this RelayPort" } };
    }
    this.attemptCount += 1;
    const attemptId = `attempt-${this.attemptCount}`;
    const state = `${attemptId}.${SECRET_MARK}-state-${this.attemptCount}`;
    this.pending.set(state, request);
    return {
      status: 200,
      body: {
        attemptId,
        address: `https://accounts.google.com/o/oauth2/v2/auth?state=${state}`,
        expiresAt: "2099-01-01T00:00:00Z",
      },
    };
  }

  private complete(
    { state, fileId }: GoogleSignInComplete,
    notifiers: readonly Notifier[],
  ): FakeAnswer {
    const request = this.pending.get(state);
    // As the real API: valid once.
    this.pending.delete(state);
    if (request === undefined) return { status: 400, body: { error: SIGN_IN_NOT_VALID } };

    const known = this.accounts.find((item) => item.email === this.signsInAs);
    if (request.purpose === "reconnect" && known?.id !== request.connectionId) {
      return {
        status: 400,
        body: {
          error:
            "This is another Google account than the one to reconnect. Sign in again and " +
            "choose the same account",
        },
      };
    }
    if (request.purpose === "choose_spreadsheet" && (fileId ?? null) === null) {
      return {
        status: 400,
        body: { error: "No Google Sheet was chosen. Start again and choose one" },
      };
    }
    const connected = {
      ...(known ??
        makeGoogleAccount({
          id: `connection-${this.accounts.length + 1}`,
          email: this.signsInAs,
        })),
      endedAt: null,
    };
    this.accounts = [...this.accounts.filter((item) => item.id !== connected.id), connected];
    if (request.purpose !== "reconnect") {
      const others = (this.files[connected.id] ?? []).filter((item) => item.id !== fileId);
      this.files[connected.id] = [
        { id: fileId ?? "", name: "Trades 2026", isViewOnly: false },
        ...others,
      ];
    }
    const result: GoogleSignInResult = {
      connection: this.withNotifiers(connected, notifiers),
      spreadsheet:
        request.purpose === "reconnect" ? null : { id: fileId ?? "", name: "Trades 2026" },
      fileProblems: request.purpose === "reconnect" ? this.fileProblems : [],
    };
    return { status: 200, body: result };
  }
}

/** The window a sign-in opens. It is never loaded: a test reads where it was sent. */
export class FakePopup {
  closed = false;
  opener: unknown = window;
  readonly document = { title: "", body: { textContent: "" } };
  /** Where it was sent, in order. */
  readonly addresses: string[] = [];
  readonly location = {
    replace: (address: string) => {
      this.addresses.push(address);
    },
  };

  close(): void {
    this.closed = true;
  }

  /** Google's address, once the window was sent there. */
  get address(): string {
    const address = this.addresses.at(-1);
    if (address === undefined) throw new Error("The window was not sent anywhere");
    return address;
  }
}

/** Let the page open windows. They are in the returned list, newest last. */
export function installFakePopups(): FakePopup[] {
  const popups: FakePopup[] = [];
  vi.spyOn(window, "open").mockImplementation(() => {
    const popup = new FakePopup();
    popups.push(popup);
    return popup as unknown as Window;
  });
  return popups;
}

/**
 * Load the return page as Google does, from the *address* a window was sent to.
 * Starts the visit, as `main.tsx` does.
 */
export function returnFromGoogle(
  address: string,
  parameters: Record<string, string> = { code: `${SECRET_MARK}-code`, picked_file_ids: "file-9" },
): ReturnVisit {
  const state = new URL(address).searchParams.get("state") ?? "";
  const query = new URLSearchParams({ state, ...parameters });
  const googleReturn = takeGoogleReturn(
    { pathname: GOOGLE_RETURN_PATH, search: `?${query.toString()}` },
    { replaceState: () => undefined },
  );
  if (googleReturn === null) throw new Error("This is not the address of the return page");
  return startReturnVisit(googleReturn);
}
