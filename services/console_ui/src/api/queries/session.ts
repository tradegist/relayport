import type { QueryClient } from "@tanstack/react-query";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiRequest, isApiError } from "../client";
import type { LoginRequest, SessionResponse } from "../types";

export const SESSION_KEY = ["session"] as const;
/** The id of the user whose data is in the cache. It outlives their session. */
const DATA_OWNER_KEY = ["session", "dataOwner"] as const;

/** Drop everything that was read under a session. */
function dropUserData(queryClient: QueryClient): void {
  queryClient.removeQueries({
    predicate: (query) => query.queryKey[0] !== SESSION_KEY[0],
  });
}

/** Have everything that was read under an earlier session read again when it is shown. */
function markUserDataOutOfDate(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({
    predicate: (query) => query.queryKey[0] !== SESSION_KEY[0],
    refetchType: "none",
  });
}

/** Record who is signed in. The data of anyone else is dropped. */
function recordDataOwner(queryClient: QueryClient, session: SessionResponse): void {
  if (queryClient.getQueryData<string>(DATA_OWNER_KEY) !== session.userId) {
    dropUserData(queryClient);
  }
  queryClient.setQueryData(DATA_OWNER_KEY, session.userId);
}

/** The current session, or `null` when not signed in. */
export function useSession() {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: SESSION_KEY,
    queryFn: async (): Promise<SessionResponse | null> => {
      try {
        const session = await apiRequest<SessionResponse>("GET", "/session");
        recordDataOwner(queryClient, session);
        return session;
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
      recordDataOwner(queryClient, session);
      // A form that waited behind the sign-in can come back hours later.
      markUserDataOutOfDate(queryClient);
      queryClient.setQueryData(SESSION_KEY, session);
    },
  });
}

export function useLogout() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => apiRequest<undefined>("DELETE", "/session"),
    // Only once the server has ended the session: after any other failure
    // the session and its cookie are still valid, so the console stays
    // signed in and says so. A 401 (already ended) shows the login through
    // createQueryClient.
    onSuccess: () => {
      dropUserData(queryClient);
      // Last: this shows the login.
      queryClient.setQueryData(SESSION_KEY, null);
    },
  });
}
