import { Alert, Button, Group, Modal, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

import type { OpenGap } from "./coverage";
import { describeGap } from "./coverage";

function GapWarning({ gap }: { gap: OpenGap }) {
  return (
    <Alert color="red" icon={<IconAlertTriangle />} title="Trades will stop being sent">
      {describeGap(gap)}
    </Alert>
  );
}

interface PauseModalProps {
  name: string;
  /** The gap pausing opens. The modal is only shown when there is one. */
  gap: OpenGap;
  isPending: boolean;
  error: string | null;
  onConfirm: () => void;
  onClose: () => void;
}

/** Shown before pausing a notifier when that leaves trades with nowhere to go. */
export function PauseNotifierModal({
  name,
  gap,
  isPending,
  error,
  onConfirm,
  onClose,
}: PauseModalProps) {
  return (
    <Modal opened onClose={onClose} title={`Pause "${name}"?`} centered>
      <Stack>
        <GapWarning gap={gap} />
        {error !== null && (
          <Alert color="red">
            {error}
          </Alert>
        )}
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
  /** The gap deleting opens, or null. Pausing opens the same one. */
  gap: OpenGap | null;
  pending: "delete" | "pause" | null;
  error: string | null;
  onDelete: () => void;
  onPause: () => void;
  onClose: () => void;
}

export function DeleteNotifierModal({
  name,
  canPause,
  gap,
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
          This removes the notifier with its settings and secrets. It cannot be undone.
        </Text>
        {gap !== null && <GapWarning gap={gap} />}
        {canPause && (
          <Text size="sm" c="dimmed">
            {gap === null
              ? "Pausing instead keeps the settings and stops sending to it."
              : "Pausing instead keeps the settings, but trades are not sent while it is paused either."}
          </Text>
        )}
        {error !== null && (
          <Alert color="red">
            {error}
          </Alert>
        )}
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
