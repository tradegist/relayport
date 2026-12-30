import type { GoogleSignInResult } from "../../api/types";

/**
 * How the window that Google returned to tells the page that opened it how the
 * sign-in ended.
 *
 * Not through `window.opener` or `popup.closed`: Google's pages can cut the
 * link between the two windows (Cross-Origin-Opener-Policy), and `closed` then
 * reads true while the window is still open.
 *
 * Every page of this origin can read the channel, so a message names its
 * sign-in by the public id and never holds the code or the `state`.
 */
const CHANNEL_NAME = "relayport-console-google-sign-in";

export type SignInEnd =
  | { kind: "completed"; result: GoogleSignInResult }
  | { kind: "cancelled" }
  /** Google reported an error. */
  | { kind: "failedAtGoogle" }
  /** The console session is over: nobody is signed in to RelayPort. */
  | { kind: "sessionEnded" }
  /** RelayPort refused the sign-in. The message is for the user. */
  | { kind: "refused"; message: string };

export type SignInMessage =
  | { kind: "ended"; attemptId: string; end: SignInEnd }
  /** The page that waited for this sign-in has its end. */
  | { kind: "received"; attemptId: string };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function areTexts(...values: unknown[]): boolean {
  return values.every((value) => typeof value === "string");
}

function isConnection(value: unknown): boolean {
  return (
    isRecord(value) &&
    areTexts(value.id, value.email, value.createdAt, value.connectedAt) &&
    (value.endedAt === null || typeof value.endedAt === "string") &&
    Array.isArray(value.notifiers) &&
    value.notifiers.every((item: unknown) => isRecord(item) && areTexts(item.id, item.name))
  );
}

function isSignInResult(value: unknown): value is GoogleSignInResult {
  return (
    isRecord(value) &&
    isConnection(value.connection) &&
    (value.spreadsheet === null ||
      (isRecord(value.spreadsheet) && areTexts(value.spreadsheet.id, value.spreadsheet.name))) &&
    Array.isArray(value.fileProblems) &&
    value.fileProblems.every(
      (item: unknown) =>
        isRecord(item) &&
        areTexts(item.notifierId, item.notifierName, item.message) &&
        typeof item.wasChecked === "boolean",
    )
  );
}

function isSignInEnd(value: unknown): value is SignInEnd {
  if (!isRecord(value)) return false;
  switch (value.kind) {
    case "completed":
      return isSignInResult(value.result);
    case "refused":
      return typeof value.message === "string";
    case "cancelled":
    case "failedAtGoogle":
    case "sessionEnded":
      return true;
    default:
      return false;
  }
}

/** Null for anything this version of the console does not send. */
export function parseSignInMessage(data: unknown): SignInMessage | null {
  if (!isRecord(data) || typeof data.attemptId !== "string") return null;
  if (data.kind === "received") return { kind: "received", attemptId: data.attemptId };
  if (data.kind === "ended" && isSignInEnd(data.end)) {
    return { kind: "ended", attemptId: data.attemptId, end: data.end };
  }
  return null;
}

export interface SignInChannel {
  send: (message: SignInMessage) => void;
  close: () => void;
}

/** Open the channel. *onMessage* gets what other windows send, never what this one does. */
export function openSignInChannel(onMessage: (message: SignInMessage) => void): SignInChannel {
  const channel = new BroadcastChannel(CHANNEL_NAME);
  channel.onmessage = (event: MessageEvent<unknown>) => {
    const message = parseSignInMessage(event.data);
    if (message !== null) onMessage(message);
  };
  return {
    send: (message) => {
      channel.postMessage(message);
    },
    close: () => {
      channel.close();
    },
  };
}
