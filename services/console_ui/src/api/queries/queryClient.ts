import type { Query } from "@tanstack/react-query";
import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";

import { isApiError } from "../client";
import { SESSION_KEY } from "./session";

/** How often the dashboard re-reads its data while nothing is being edited. */
export const REFRESH_INTERVAL_MS = 20_000;

/**
 * When a list of the dashboard is read again by itself: every *intervalMs*,
 * when the tab is shown, and when a component that uses it mounts. TanStack
 * Query skips the interval while the tab is hidden.
 *
 * *paused*: a form is open. Nothing is read again under it, its opening
 * included, so that a refresh cannot change what the operator is editing.
 * What was never read is loaded all the same (a link to a form), and so is
 * what was invalidated while nothing showed it (a new sign-in).
 */
export function refreshOptions({ paused, intervalMs }: { paused: boolean; intervalMs: number }) {
  return {
    refetchInterval: paused ? (false as const) : intervalMs,
    refetchOnWindowFocus: !paused,
    refetchOnMount: (query: Pick<Query, "state">) => !paused || query.state.isInvalidated,
  };
}

/**
 * Build the app's query client.
 *
 * A 401 from any call other than the session check means the session ended
 * (expired, signed out elsewhere, password changed). Marking the session as
 * gone is all that is needed: `RequireSession` then shows the login. What was
 * read stays, for a form that waits behind it; a sign-in as another user, or
 * signing out, drops it (`session.ts`).
 */
export function createQueryClient(options: { retry?: boolean } = {}): QueryClient {
  const retry = options.retry ?? true;
  const onError = (error: unknown): void => {
    if (isApiError(error) && error.status === 401) {
      client.setQueryData(SESSION_KEY, null);
    }
  };
  const client: QueryClient = new QueryClient({
    queryCache: new QueryCache({ onError }),
    mutationCache: new MutationCache({ onError }),
    defaultOptions: {
      queries: {
        // One retry: two failed fetches in a row put a query in its error
        // state, which is when the dashboard says its data is stale.
        retry: retry ? 1 : false,
        staleTime: 5_000,
        // Data nothing shows is kept: a form can wait behind the sign-in for
        // hours, and it needs its data to be shown again.
        gcTime: Infinity,
      },
      // A change is never repeated behind the operator's back.
      mutations: { retry: false },
    },
  });
  return client;
}
