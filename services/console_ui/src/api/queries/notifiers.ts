import type { QueryClient } from "@tanstack/react-query";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiRequest } from "../client";
import type {
  Notifier,
  NotifierCreate,
  NotifierListResponse,
  NotifierPatch,
  NotifierTestResult,
} from "../types";
import { GOOGLE_ACCOUNTS_KEY } from "./googleAccounts";
import { REFRESH_INTERVAL_MS } from "./queryClient";

export const NOTIFIERS_KEY = ["notifiers"] as const;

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

/** Read again what a change to *notifier* changes elsewhere: each Google account lists its notifiers. */
function refreshAfterChange(queryClient: QueryClient, notifier: Notifier | undefined): void {
  void queryClient.invalidateQueries({ queryKey: NOTIFIERS_KEY });
  if (notifier?.type === "google_sheet") {
    void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY });
  }
}

export function useCreateNotifier() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: NotifierCreate) => apiRequest<Notifier>("POST", "/notifiers", body),
    onSuccess: (notifier) => {
      queryClient.setQueryData<NotifierListResponse>(NOTIFIERS_KEY, (list) =>
        replaceInList(list, notifier),
      );
      refreshAfterChange(queryClient, notifier);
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
      refreshAfterChange(queryClient, notifier);
    },
  });
}

export function useDeleteNotifier() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      apiRequest<undefined>("DELETE", `/notifiers/${encodeURIComponent(id)}`),
    onSuccess: (_result, id) => {
      const deleted = queryClient
        .getQueryData<NotifierListResponse>(NOTIFIERS_KEY)
        ?.notifiers.find((item) => item.id === id);
      queryClient.setQueryData<NotifierListResponse>(NOTIFIERS_KEY, (list) =>
        list === undefined
          ? undefined
          : {
              ...list,
              notifiers: list.notifiers.filter((item) => item.id !== id),
            },
      );
      refreshAfterChange(queryClient, deleted);
    },
  });
}

/**
 * Have the trades that wait for a notifier tried now, with its saved settings.
 * The answer waits some seconds for the try, and gives the notifier as it is
 * then: without its last problem when the trades were written.
 */
export function useTryWaitingTrades() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      apiRequest<Notifier>("POST", `/notifiers/${encodeURIComponent(id)}/try-waiting-trades`),
    onSuccess: (notifier) => {
      queryClient.setQueryData<NotifierListResponse>(NOTIFIERS_KEY, (list) =>
        replaceInList(list, notifier),
      );
      // The list behind the form shows the deliveries, which the try changed.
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
