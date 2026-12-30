import { errorMessage, isApiError } from "../../api/client";
import { completeGoogleSignIn } from "../../api/queries/googleAccounts";
import type { GoogleReturn } from "./googleReturn";
import type { SignInEnd } from "./signInChannel";
import { openSignInChannel } from "./signInChannel";

/** How long the page that asked for the sign-in has to say that it has its end. */
export const RECEIPT_WAIT_MS = 2_000;

export type ReturnVisitState =
  /** The page was opened by hand. */
  | { step: "empty" }
  | { step: "finishing" }
  | {
      step: "ended";
      end: SignInEnd;
      /** Whether the page that asked for it has the end. Null while that is not known. */
      isReceived: boolean | null;
    };

/** One load of the return page. A store for `useSyncExternalStore`. */
export interface ReturnVisit {
  getState: () => ReturnVisitState;
  subscribe: (listener: () => void) => () => void;
}

async function finishSignIn(googleReturn: GoogleReturn): Promise<SignInEnd> {
  if (googleReturn.kind === "cancelled") return { kind: "cancelled" };
  if (googleReturn.kind !== "answered") return { kind: "failedAtGoogle" };
  const { state, code, fileId } = googleReturn;
  try {
    return { kind: "completed", result: await completeGoogleSignIn({ state, code, fileId }) };
  } catch (error) {
    if (isApiError(error) && error.status === 401) return { kind: "sessionEnded" };
    return { kind: "refused", message: errorMessage(error) };
  }
}

/**
 * Finish the sign-in Google returned from, and tell the page that asked for it.
 *
 * Call it once per load of the page, outside React: RelayPort accepts a sign-in
 * once, and StrictMode runs effects twice in development.
 */
export function startReturnVisit(googleReturn: GoogleReturn): ReturnVisit {
  let state: ReturnVisitState = { step: googleReturn.kind === "empty" ? "empty" : "finishing" };
  const listeners = new Set<() => void>();
  const setState = (next: ReturnVisitState) => {
    state = next;
    for (const listener of listeners) listener();
  };

  const run = async () => {
    const end = await finishSignIn(googleReturn);
    const attemptId = googleReturn.kind === "empty" ? null : googleReturn.attemptId;
    if (attemptId === null) {
      setState({ step: "ended", end, isReceived: false });
      return;
    }
    setState({ step: "ended", end, isReceived: null });
    // Stays open: a page that was asleep can still answer late.
    const channel = openSignInChannel((message) => {
      if (message.kind !== "received" || message.attemptId !== attemptId) return;
      channel.close();
      setState({ step: "ended", end, isReceived: true });
    });
    channel.send({ kind: "ended", attemptId, end });
    window.setTimeout(() => {
      if (state.step === "ended" && state.isReceived === null) {
        setState({ step: "ended", end, isReceived: false });
      }
    }, RECEIPT_WAIT_MS);
  };
  if (googleReturn.kind !== "empty") void run();

  return {
    getState: () => state,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}
