import { Alert, Button, Group, Modal, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

import type { Notifier } from "../api/types";
import { useFocusReturnOnUnmount } from "../components/useFocusReturnOnUnmount";
import { describeDeletion, describePause, describePauseInstead } from "./consequences";
import type { SomeRelaysWithoutNotifier } from "./relaysWithoutNotifier";
import {
  describeRelaysWithoutNotifier,
  summariseRelaysWithoutNotifier,
} from "./relaysWithoutNotifier";

function NoNotifierWarning({ withoutNotifier }: { withoutNotifier: SomeRelaysWithoutNotifier }) {
  return (
    <Alert
      color="red"
      icon={<IconAlertTriangle />}
      title={summariseRelaysWithoutNotifier(withoutNotifier, "afterConfirming")}
    >
      {describeRelaysWithoutNotifier(withoutNotifier, "afterConfirming")}
    </Alert>
  );
}

interface PauseModalProps {
  notifier: Notifier;
  /** The relays pausing leaves without a notifier, or null. */
  withoutNotifier: SomeRelaysWithoutNotifier | null;
  isPending: boolean;
  error: string | null;
  onConfirm: () => void;
  onClose: () => void;
}

/** Shown before a pause that leaves trades with nowhere to go, or that some already wait for. */
export function PauseNotifierModal({
  notifier,
  withoutNotifier,
  isPending,
  error,
  onConfirm,
  onClose,
}: PauseModalProps) {
  useFocusReturnOnUnmount();
  const consequence = describePause(notifier);
  return (
    <Modal opened onClose={onClose} title={`Pause "${notifier.name}"?`} centered>
      <Stack>
        {withoutNotifier !== null && <NoNotifierWarning withoutNotifier={withoutNotifier} />}
        {consequence !== null && <Text size="sm">{consequence}</Text>}
        {error !== null && <Alert color="red">{error}</Alert>}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            Keep it on
          </Button>
          <Button color="red" loading={isPending} onClick={onConfirm}>
            Pause notifier
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

interface DeleteModalProps {
  notifier: Notifier;
  /** Offer "Pause instead" — pointless for a notifier that is already paused. */
  canPause: boolean;
  /** The relays deleting leaves without a notifier, or null. Pausing leaves the same ones. */
  withoutNotifier: SomeRelaysWithoutNotifier | null;
  pending: "delete" | "pause" | null;
  error: string | null;
  onDelete: () => void;
  onPause: () => void;
  onClose: () => void;
}

export function DeleteNotifierModal({
  notifier,
  canPause,
  withoutNotifier,
  pending,
  error,
  onDelete,
  onPause,
  onClose,
}: DeleteModalProps) {
  useFocusReturnOnUnmount();
  return (
    <Modal opened onClose={onClose} title={`Delete "${notifier.name}"?`} centered>
      <Stack>
        <Text size="sm">{describeDeletion(notifier)}</Text>
        {withoutNotifier !== null && <NoNotifierWarning withoutNotifier={withoutNotifier} />}
        {canPause && (
          <Text size="sm" c="dimmed">
            {describePauseInstead(notifier, withoutNotifier !== null)}
          </Text>
        )}
        {error !== null && <Alert color="red">{error}</Alert>}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose} disabled={pending !== null}>
            Cancel
          </Button>
          {canPause && (
            <Button
              variant="default"
              loading={pending === "pause"}
              disabled={pending === "delete"}
              onClick={onPause}
            >
              Pause instead
            </Button>
          )}
          <Button
            color="red"
            loading={pending === "delete"}
            disabled={pending === "pause"}
            onClick={onDelete}
          >
            Delete notifier
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
