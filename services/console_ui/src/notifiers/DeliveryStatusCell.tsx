import { Group, Stack, Text } from "@mantine/core";
import {
  IconAlertTriangle,
  IconCircleCheck,
  IconCircleDashed,
  IconClock,
  IconPlayerPause,
  IconPlugConnectedX,
  IconQuestionMark,
  IconRefresh,
} from "@tabler/icons-react";
import type { ComponentType } from "react";

import { relativeAge } from "../components/status/Freshness";
import {
  type DeliveryStatus,
  type DeliveryStatusKind,
  deliveryStatusLabel,
  describeDeliveryStatus,
  describeNotDelivered,
} from "./deliveryStatus";
import { describeNextWrite } from "./tradeQueue/limitWait";

interface Appearance {
  icon: ComponentType<{ size?: number; color?: string; "aria-hidden"?: boolean }>;
  /** Mantine colour of the icon. Grey is the default; red means "needs you". */
  color: string;
}

// A Record over the status kinds: a new kind fails the typecheck here until
// it is given an icon. The word next to the icon carries the state.
const APPEARANCE: Record<DeliveryStatusKind, Appearance> = {
  unknown: { icon: IconQuestionMark, color: "gray" },
  paused: { icon: IconPlayerPause, color: "gray" },
  pausedByRelayPort: { icon: IconPlayerPause, color: "red" },
  accountNotConnected: { icon: IconPlugConnectedX, color: "red" },
  accountAccessEnded: { icon: IconPlugConnectedX, color: "red" },
  noDeliveries: { icon: IconCircleDashed, color: "gray" },
  noDeliveriesSinceTurnedOn: { icon: IconCircleDashed, color: "gray" },
  retrying: { icon: IconRefresh, color: "yellow" },
  failing: { icon: IconAlertTriangle, color: "red" },
  waiting: { icon: IconClock, color: "gray" },
  healthy: { icon: IconCircleCheck, color: "green" },
};

interface DeliveryStatusCellProps {
  status: DeliveryStatus;
  /** Says when RelayPort will pause the notifier. Null while it is not about to. */
  comingPause: string | null;
  /** Current time in ms, from one clock shared by the whole list. */
  now: number;
}

export function DeliveryStatusCell({ status, comingPause, now }: DeliveryStatusCellProps) {
  const { icon: Icon, color } = APPEARANCE[status.kind];
  const lastAgo = "lastAt" in status ? relativeAge(Date.parse(status.lastAt), now) : "";
  const notDelivered = describeNotDelivered(status);
  return (
    <Stack gap={0}>
      <Group gap={6} wrap="nowrap">
        <Icon size={16} color={`var(--mantine-color-${color}-6)`} aria-hidden />
        <Text size="sm" fw={600}>
          {deliveryStatusLabel(status.kind)}
        </Text>
      </Group>
      <Text size="xs" c="dimmed">
        {describeDeliveryStatus(status, lastAgo)}
      </Text>
      {status.kind === "waiting" && (
        <Text size="xs" c="dimmed">
          {describeNextWrite(status.limitWait, status.waitingTradeCount)}
        </Text>
      )}
      {comingPause !== null && (
        <Group gap={6} wrap="nowrap" align="flex-start">
          <IconAlertTriangle
            size={14}
            color="var(--mantine-color-yellow-6)"
            style={{ flexShrink: 0, marginTop: 2 }}
            aria-hidden
          />
          <Text size="xs">{comingPause}</Text>
        </Group>
      )}
      {notDelivered !== null && (
        <Text size="xs" c="red">
          {notDelivered}
        </Text>
      )}
    </Stack>
  );
}
