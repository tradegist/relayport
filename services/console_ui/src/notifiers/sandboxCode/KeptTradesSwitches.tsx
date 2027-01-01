import { Alert, Stack, Switch } from "@mantine/core";

import { errorMessageWithWait } from "../../api/client";
import { useKeepLatestTrades } from "../../api/queries/relays";
import type { RelayPreviewTrades, RelaySummary } from "../../api/types";
import { relayLabelOfId } from "../format";

interface KeptTradesSwitchesProps {
  /** The relays the notifier applies to. */
  relaysInScope: readonly RelayPreviewTrades[];
  relays: readonly RelaySummary[];
}

/** Whether each relay keeps its latest trades. A setting of the relay, not of the form. */
export function KeptTradesSwitches({ relaysInScope, relays }: KeptTradesSwitchesProps) {
  const keepLatestTrades = useKeepLatestTrades();
  return (
    <Stack gap="xs">
      {relaysInScope.map((relay) => (
        <Switch
          key={relay.relayId}
          size="xs"
          label={`Keep the latest trades of ${relayLabelOfId(relay.relayId, relays)} for the preview`}
          description="A setting of the relay, shared by all your notifiers. Applies at once. Turning it off deletes them."
          checked={relay.keepsLatestTrade}
          disabled={keepLatestTrades.isPending}
          onChange={(event) => {
            keepLatestTrades.mutate({
              relayId: relay.relayId,
              keeps: event.currentTarget.checked,
            });
          }}
        />
      ))}
      {keepLatestTrades.isError && (
        <Alert color="red" role="alert">
          {errorMessageWithWait(keepLatestTrades.error)}
        </Alert>
      )}
    </Stack>
  );
}
