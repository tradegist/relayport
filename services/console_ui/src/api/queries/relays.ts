import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiRequest } from "../client";
import type { PreviewTradesResponse, RelayId, RelayListResponse, RelaySettings } from "../types";
import { PREVIEW_TRADES_KEY } from "./sandboxCode";

export const RELAYS_KEY = ["relays"] as const;

/** The relays this instance runs. They only change with a redeploy. */
export function useRelays() {
  return useQuery({
    queryKey: RELAYS_KEY,
    queryFn: () => apiRequest<RelayListResponse>("GET", "/relays"),
    staleTime: 5 * 60_000,
  });
}

/** Keep the latest trades of a relay for the preview, or not. Turning it off deletes them. */
export function useKeepLatestTrades() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ relayId, keeps }: { relayId: RelayId; keeps: boolean }) =>
      apiRequest<RelaySettings>("PATCH", `/relays/${encodeURIComponent(relayId)}`, {
        keepsLatestTrade: keeps,
      }),
    onSuccess: ({ id, keepsLatestTrade }) => {
      queryClient.setQueryData<PreviewTradesResponse>(PREVIEW_TRADES_KEY, (trades) =>
        trades === undefined
          ? undefined
          : {
              ...trades,
              relays: trades.relays.map((relay) =>
                relay.relayId === id
                  ? {
                      ...relay,
                      keepsLatestTrade,
                      latestTrades: keepsLatestTrade ? relay.latestTrades : [],
                    }
                  : relay,
              ),
            },
      );
    },
  });
}
