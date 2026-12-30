import { Button, Group, Modal, Stack, Text } from "@mantine/core";

import { useFocusReturnOnUnmount } from "../useFocusReturnOnUnmount";

interface DiscardChangesModalProps {
  onKeepEditing: () => void;
  onDiscard: () => void;
}

/**
 * The question before a form with unsaved changes is left. Render it only while
 * it is asked: the Escape that opens it would also close one that was mounted.
 */
export function DiscardChangesModal({ onKeepEditing, onDiscard }: DiscardChangesModalProps) {
  useFocusReturnOnUnmount();
  return (
    <Modal opened onClose={onKeepEditing} title="Discard your changes?" centered>
      <Stack>
        <Text size="sm">The changes in this form have not been saved.</Text>
        <Group justify="flex-end">
          <Button variant="default" onClick={onKeepEditing}>
            Keep editing
          </Button>
          <Button color="red" onClick={onDiscard}>
            Discard
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
