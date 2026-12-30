import { Button, Group, Stack, Text } from "@mantine/core";

import type { GoogleSheetNotifier } from "../../api/types";
import { destinationLabel } from "../format";

interface GoogleSheetNoticeProps {
  notifier: GoogleSheetNotifier;
  onDelete: () => void;
  onClose: () => void;
}

/**
 * What the drawer shows for a Google Sheet notifier, which has no form: where
 * it writes, and the only changes the console offers for it.
 */
export function GoogleSheetNotice({ notifier, onDelete, onClose }: GoogleSheetNoticeProps) {
  return (
    <Stack>
      <Text size="sm">
        Google Sheet — writes one row for each trade to{" "}
        <Text span fw={600} style={{ overflowWrap: "anywhere" }}>
          {destinationLabel(notifier)}
        </Text>
        .
      </Text>
      <Text size="sm" c="dimmed">
        A Google Sheet notifier cannot be edited here yet. You can turn it on or off in the list, or
        delete it.
      </Text>
      <Group justify="space-between">
        <Button variant="subtle" color="red" onClick={onDelete}>
          Delete
        </Button>
        <Button variant="default" onClick={onClose}>
          Close
        </Button>
      </Group>
    </Stack>
  );
}
