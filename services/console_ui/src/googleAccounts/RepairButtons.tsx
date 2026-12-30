import { Button, Group, Text } from "@mantine/core";

import type { GoogleSignInRequest } from "../api/types";

interface RepairButtonsProps {
  /** Called by a click: it opens Google's window. */
  onRepair: (purpose: GoogleSignInRequest["purpose"]) => void;
}

/** The two ways to give RelayPort access to a Google account again. */
export function RepairButtons({ onRepair }: RepairButtonsProps) {
  return (
    <>
      <Group gap="xs">
        <Button
          size="xs"
          onClick={() => {
            onRepair("reconnect");
          }}
        >
          Reconnect Google
        </Button>
        <Button
          size="xs"
          variant="default"
          onClick={() => {
            onRepair("choose_spreadsheet");
          }}
        >
          Choose any Google Sheet
        </Button>
      </Group>
      <Text size="xs" c="dimmed">
        If none of your files are listed at Google, choose any Google Sheet with the same account.
        This repairs the access too, and your notifiers keep their own files.
      </Text>
    </>
  );
}
