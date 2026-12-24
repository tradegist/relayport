import { Alert, Button, Group, Modal, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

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
  name: string;
  /** The relays pausing leaves without a notifier. The modal is only shown when there are some. */
  withoutNotifier: SomeRelaysWithoutNotifier;
  isPending: boolean;
  error: string | null;
  onConfirm: () => void;
  onClose: () => void;
}

/** Shown before pausing a notifier when that leaves trades with nowhere to go. */
export function PauseNotifierModal({
  name,
  withoutNotifier,
  isPending,
  error,
  onConfirm,
  onClose,
}: PauseModalProps) {
  return (
    <Modal opened onClose={onClose} title={`Pause "${name}"?`} centered>
      <Stack>
        <NoNotifierWarning withoutNotifier={withoutNotifier} />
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
  name: string;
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
  name,
  canPause,
  withoutNotifier,
  pending,
  error,
  onDelete,
  onPause,
  onClose,
}: DeleteModalProps) {
  return (
    <Modal opened onClose={onClose} title={`Delete "${name}"?`} centered>
      <Stack>
        <Text size="sm">
          This deletes the notifier along with its settings and secrets. This cannot be undone.
        </Text>
        {withoutNotifier !== null && <NoNotifierWarning withoutNotifier={withoutNotifier} />}
        {canPause && (
          <Text size="sm" c="dimmed">
            {withoutNotifier === null
              ? "Pausing instead keeps the settings and stops sending to it."
              : "Pausing instead keeps the settings, but trades are not sent while it is paused either."}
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
