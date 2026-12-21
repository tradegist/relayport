import {
  MutationCache,
  QueryCache,
  QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { apiRequest, isApiError } from "./client";
import type {
  LoginRequest,
  Notifier,
  NotifierCreate,
  NotifierListResponse,
  NotifierPatch,
  NotifierTestResult,
  RelayListResponse,
  SessionResponse,
} from "./types";

export const SESSION_KEY = ["session"] as const;
export const NOTIFIERS_KEY = ["notifiers"] as const;
export const RELAYS_KEY = ["relays"] as const;

/** How often the dashboard re-reads its data while nothing is being edited. */
export const REFRESH_INTERVAL_MS = 20_000;

/**
 * Build the app's query client.
 *
 * A 401 from any call other than the session check means the session ended
 * (expired, signed out elsewhere, password changed). Marking the session as
 * gone is all that is needed: `RequireSession` then shows the login.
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
      },
      // A change is never repeated behind the operator's back.
      mutations: { retry: false },
    },
  });
  return client;
}

// ── Session ──────────────────────────────────────────────────────────

/** The current session, or `null` when not signed in. */
export function useSession() {
  return useQuery({
    queryKey: SESSION_KEY,
    queryFn: async (): Promise<SessionResponse | null> => {
      try {
        return await apiRequest<SessionResponse>("GET", "/session");
      } catch (error) {
        if (isApiError(error) && error.status === 401) return null;
        throw error;
      }
    },
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
}

export function useLogin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: LoginRequest) => apiRequest<SessionResponse>("POST", "/session", body),
    onSuccess: (session) => {
      queryClient.setQueryData(SESSION_KEY, session);
    },
  });
}

export function useLogout() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => apiRequest<undefined>("DELETE", "/session"),
    onSettled: () => {
      // Signed out even if the call failed: drop everything that was read
      // under the session, then show the login.
      queryClient.removeQueries({ queryKey: NOTIFIERS_KEY });
      queryClient.removeQueries({ queryKey: RELAYS_KEY });
      queryClient.setQueryData(SESSION_KEY, null);
    },
  });
}

// ── Notifiers ────────────────────────────────────────────────────────

export function useNotifiers(options: { paused: boolean }) {
  return useQuery({
    queryKey: NOTIFIERS_KEY,
    queryFn: () => apiRequest<NotifierListResponse>("GET", "/notifiers"),
    // Paused while a form is open, so a refresh cannot change what the
    // operator is editing. TanStack Query already skips the interval while
    // the tab is hidden.
    refetchInterval: options.paused ? false : REFRESH_INTERVAL_MS,
    refetchOnWindowFocus: !options.paused,
  });
}

function replaceInList(
  list: NotifierListResponse | undefined,
  notifier: Notifier,
): NotifierListResponse | undefined {
  if (list === undefined) return undefined;
  const exists = list.notifiers.some((item) => item.id === notifier.id);
  return {
    ...list,
    notifiers: exists
      ? list.notifiers.map((item) => (item.id === notifier.id ? notifier : item))
      : [...list.notifiers, notifier],
  };
}

export function useCreateNotifier() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: NotifierCreate) => apiRequest<Notifier>("POST", "/notifiers", body),
    onSuccess: (notifier) => {
      queryClient.setQueryData<NotifierListResponse>(NOTIFIERS_KEY, (list) =>
        replaceInList(list, notifier),
      );
      void queryClient.invalidateQueries({ queryKey: NOTIFIERS_KEY });
    },
  });
}

export function useUpdateNotifier() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: NotifierPatch }) =>
      apiRequest<Notifier>("PATCH", `/notifiers/${encodeURIComponent(id)}`, patch),
    onSuccess: (notifier) => {
      queryClient.setQueryData<NotifierListResponse>(NOTIFIERS_KEY, (list) =>
        replaceInList(list, notifier),
      );
      void queryClient.invalidateQueries({ queryKey: NOTIFIERS_KEY });
    },
  });
}

export function useDeleteNotifier() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      apiRequest<undefined>("DELETE", `/notifiers/${encodeURIComponent(id)}`),
    onSuccess: (_result, id) => {
      queryClient.setQueryData<NotifierListResponse>(NOTIFIERS_KEY, (list) =>
        list === undefined
          ? undefined
          : {
              ...list,
              notifiers: list.notifiers.filter((item) => item.id !== id),
            },
      );
      void queryClient.invalidateQueries({ queryKey: NOTIFIERS_KEY });
    },
  });
}

export type TestRequest =
  // Unsaved notifier: every value comes from the form.
  | { kind: "unsaved"; payload: NotifierCreate }
  // Saved notifier: stored values (secrets included) with the form's
  // unsaved changes applied for this one delivery.
  | { kind: "saved"; id: string; patch: NotifierPatch | null };

export function useTestNotifier() {
  return useMutation({
    mutationFn: (request: TestRequest) =>
      request.kind === "unsaved"
        ? apiRequest<NotifierTestResult>("POST", "/notifiers/test", request.payload)
        : apiRequest<NotifierTestResult>(
            "POST",
            `/notifiers/${encodeURIComponent(request.id)}/test`,
            request.patch ?? undefined,
          ),
  });
}

// ── Relays ───────────────────────────────────────────────────────────

/** The relays this instance runs. They only change with a redeploy. */
export function useRelays() {
  return useQuery({
    queryKey: RELAYS_KEY,
    queryFn: () => apiRequest<RelayListResponse>("GET", "/relays"),
    staleTime: 5 * 60_000,
  });
}
