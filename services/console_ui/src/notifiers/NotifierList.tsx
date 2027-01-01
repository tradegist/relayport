import {
  ActionIcon,
  Anchor,
  Badge,
  Group,
  Menu,
  Paper,
  Stack,
  Switch,
  Table,
  Text,
} from "@mantine/core";
import type { MouseEvent } from "react";
import { useElementSize } from "@mantine/hooks";
import { IconDots, IconPencil, IconTrash } from "@tabler/icons-react";
import { Link, useNavigate } from "react-router";

import type { GoogleAccount, Notifier, NotifierListResponse, RelaySummary } from "../api/types";
import { useNow } from "../components/status/Freshness";
import { DeliveryStatusCell } from "./DeliveryStatusCell";
import { findDeliveryStatus } from "./deliveryStatus";
import { destinationLabel, scopeLabel, typeLabel } from "./format";
import { findComingPause } from "./tradeQueue/relayPortPause";

/** Below this width the list is stacked cards instead of a table. */
const COMPACT_BELOW_PX = 760;

interface NotifierListProps {
  notifiers: readonly Notifier[];
  /** The relays the instance runs: a notifier's scope lists their ids. */
  relays: readonly RelaySummary[];
  /** Per-notifier delivery records; null when they could not be read. */
  deliverySummaries: NotifierListResponse["deliverySummaries"];
  /** The Google accounts the user connected; null while they are not known. */
  googleAccounts: readonly GoogleAccount[] | null;
  /** The notifier whose on/off change is in flight, if any. */
  busyId: string | null;
  onToggle: (notifier: Notifier, enabled: boolean) => void;
  onDelete: (notifier: Notifier) => void;
}

interface RowProps extends Omit<NotifierListProps, "notifiers"> {
  notifier: Notifier;
}

function RowDeliveryStatus({
  notifier,
  deliverySummaries,
  googleAccounts,
  now,
}: RowProps & { now: number }) {
  const status = findDeliveryStatus(notifier, deliverySummaries, googleAccounts);
  return <DeliveryStatusCell status={status} comingPause={findComingPause(notifier)} now={now} />;
}

function editPath(notifier: Notifier): string {
  return `/notifiers/${encodeURIComponent(notifier.id)}`;
}

/** Keeps a click inside a table cell from reaching the row, which opens the drawer. */
function stopRowClick(event: MouseEvent) {
  event.stopPropagation();
}

function EnabledSwitch({ notifier, busyId, onToggle }: RowProps) {
  return (
    <Switch
      checked={notifier.enabled}
      disabled={busyId !== null}
      // The word carries the state; colour alone never does.
      label={notifier.enabled ? "On" : "Paused"}
      aria-label={`${notifier.name} enabled`}
      onChange={(event) => {
        onToggle(notifier, event.currentTarget.checked);
      }}
      onClick={(event) => {
        event.stopPropagation();
      }}
    />
  );
}

function RowMenu({ notifier, onDelete }: RowProps) {
  return (
    <Menu position="bottom-end" withinPortal>
      <Menu.Target>
        <ActionIcon
          variant="subtle"
          color="gray"
          aria-label={`Actions for ${notifier.name}`}
          onClick={(event) => {
            event.stopPropagation();
          }}
        >
          <IconDots size={18} />
        </ActionIcon>
      </Menu.Target>
      <Menu.Dropdown
        onClick={(event) => {
          event.stopPropagation();
        }}
      >
        <Menu.Item component={Link} to={editPath(notifier)} leftSection={<IconPencil size={16} />}>
          Edit
        </Menu.Item>
        <Menu.Item
          color="red"
          leftSection={<IconTrash size={16} />}
          onClick={() => {
            onDelete(notifier);
          }}
        >
          Delete
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

function NameLink({ notifier }: { notifier: Notifier }) {
  return (
    <Anchor
      component={Link}
      to={editPath(notifier)}
      fw={600}
      c="inherit"
      onClick={(event) => {
        event.stopPropagation();
      }}
    >
      {notifier.name}
    </Anchor>
  );
}

interface ListLayoutProps extends NotifierListProps {
  now: number;
}

function NotifierTable({ notifiers, now, ...rowProps }: ListLayoutProps) {
  const navigate = useNavigate();
  return (
    <Table verticalSpacing="sm" highlightOnHover>
      <Table.Thead>
        <Table.Tr>
          <Table.Th>Name</Table.Th>
          <Table.Th>Type</Table.Th>
          <Table.Th>Destination</Table.Th>
          <Table.Th>Applies to</Table.Th>
          <Table.Th>Last delivery</Table.Th>
          <Table.Th>On</Table.Th>
          <Table.Th aria-label="Actions" />
        </Table.Tr>
      </Table.Thead>
      <Table.Tbody>
        {notifiers.map((notifier) => (
          <Table.Tr
            key={notifier.id}
            style={{ cursor: "pointer" }}
            onClick={() => void navigate(editPath(notifier))}
          >
            <Table.Td>
              <NameLink notifier={notifier} />
            </Table.Td>
            <Table.Td>{typeLabel(notifier.type)}</Table.Td>
            <Table.Td>
              <Text size="sm" style={{ wordBreak: "break-all" }}>
                {destinationLabel(notifier)}
              </Text>
            </Table.Td>
            <Table.Td>{scopeLabel(notifier.relays, rowProps.relays)}</Table.Td>
            <Table.Td>
              <RowDeliveryStatus notifier={notifier} now={now} {...rowProps} />
            </Table.Td>
            {/* The cells holding controls never open the drawer. The stop is
                on the cell, not the control: a click on the switch's track or
                label lands on its <label>, outside the input's own handler. */}
            <Table.Td onClick={stopRowClick}>
              <EnabledSwitch notifier={notifier} {...rowProps} />
            </Table.Td>
            <Table.Td onClick={stopRowClick}>
              <Group justify="flex-end">
                <RowMenu notifier={notifier} {...rowProps} />
              </Group>
            </Table.Td>
          </Table.Tr>
        ))}
      </Table.Tbody>
    </Table>
  );
}

function NotifierCards({ notifiers, now, ...rowProps }: ListLayoutProps) {
  return (
    <Stack gap="sm">
      {notifiers.map((notifier) => (
        <Paper key={notifier.id} withBorder p="sm" component="article" aria-label={notifier.name}>
          <Stack gap="xs">
            <Group justify="space-between" wrap="nowrap" align="flex-start">
              <div>
                <NameLink notifier={notifier} />
                <Text size="sm" c="dimmed" style={{ wordBreak: "break-all" }}>
                  {destinationLabel(notifier)}
                </Text>
              </div>
              <RowMenu notifier={notifier} {...rowProps} />
            </Group>
            <RowDeliveryStatus notifier={notifier} now={now} {...rowProps} />
            <Group justify="space-between">
              <Group gap="xs">
                <Badge variant="default">{typeLabel(notifier.type)}</Badge>
                <Text size="sm">{scopeLabel(notifier.relays, rowProps.relays)}</Text>
              </Group>
              <EnabledSwitch notifier={notifier} {...rowProps} />
            </Group>
          </Stack>
        </Paper>
      ))}
    </Stack>
  );
}

/**
 * The notifiers, as a table or — when the list has little room — as cards.
 *
 * The switch is on the container's own width, not the viewport's: later
 * phases put this list in a half-width column on a wide screen.
 */
export function NotifierList(props: NotifierListProps) {
  const { ref, width } = useElementSize();
  // One clock for every row's "… ago".
  const now = useNow();
  // Width is 0 until measured; start with the table.
  const compact = width > 0 && width < COMPACT_BELOW_PX;
  return (
    <div ref={ref}>
      {compact ? <NotifierCards {...props} now={now} /> : <NotifierTable {...props} now={now} />}
    </div>
  );
}
