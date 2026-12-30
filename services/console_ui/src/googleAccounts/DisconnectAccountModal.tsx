import { Alert, Button, Group, Modal, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

import type { GoogleAccount } from "../api/types";
import { useFocusReturnOnUnmount } from "../components/useFocusReturnOnUnmount";

interface DisconnectAccountModalProps {
  account: GoogleAccount;
  isPending: boolean;
  error: string | null;
  onConfirm: () => void;
  onClose: () => void;
}

/** Says which notifiers stop before a Google account is disconnected. */
export function DisconnectAccountModal({
  account,
  isPending,
  error,
  onConfirm,
  onClose,
}: DisconnectAccountModalProps) {
  useFocusReturnOnUnmount();
  const names = account.notifiers.map((notifier) => notifier.name).join(", ");
  return (
    <Modal
      opened
      onClose={onClose}
      title={`Disconnect ${account.email}?`}
      centered
      styles={{ title: { overflowWrap: "anywhere" } }}
    >
      <Stack>
        {account.notifiers.length === 0 ? (
          <Text size="sm">No notifier uses this account. Rows already in your sheets stay.</Text>
        ) : (
          <>
            <Alert
              color="red"
              icon={<IconAlertTriangle />}
              title={
                account.notifiers.length === 1
                  ? "This notifier will stop writing to the sheet"
                  : "These notifiers will stop writing to their sheets"
              }
            >
              <Text size="sm" style={{ overflowWrap: "anywhere" }}>
                {names}
              </Text>
            </Alert>
            <Text size="sm">
              {account.notifiers.length === 1
                ? "To start it again, open it and choose a Google Sheet. Until then its trades wait as long as it keeps them."
                : "To start them again, choose a Google Sheet in each one. Until then their trades wait as long as each notifier keeps them."}{" "}
              Rows already in your sheets stay.
            </Text>
          </>
        )}
        {error !== null && <Alert color="red">{error}</Alert>}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose} disabled={isPending}>
            Cancel
          </Button>
          <Button color="red" loading={isPending} onClick={onConfirm}>
            Disconnect account
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
