import { Alert, Button, Center, Drawer, Group, Loader, Modal, Stack, Text } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { useState } from "react";
import { useNavigate, useParams } from "react-router";

import { errorMessage } from "../api/client";
import { useNotifiers } from "../api/queries/notifiers";
import { useRelays } from "../api/queries/relays";
import { GoogleSheetNotice } from "./googleSheet/GoogleSheetNotice";
import { useNotifierActions } from "./useNotifierActions";
import { WebhookForm } from "./webhook/WebhookForm";

/**
 * Add or edit a notifier. Rendered by the `/notifiers/new` and
 * `/notifiers/:notifierId` routes over the dashboard, so the URL can be
 * linked to and Back closes the drawer.
 */
export function NotifierDrawer() {
  const { notifierId } = useParams();
  const navigate = useNavigate();
  const isPhone = useMediaQuery("(max-width: 48em)");
  // Same query as the dashboard (shared cache). Paused: no refresh under a form.
  const notifiers = useNotifiers({ paused: true });
  const relays = useRelays();
  const [dirty, setDirty] = useState(false);
  const [confirmingDiscard, setConfirmingDiscard] = useState(false);

  const close = () => void navigate("/");
  const requestClose = () => {
    if (dirty) setConfirmingDiscard(true);
    else close();
  };

  const list = notifiers.data?.notifiers ?? [];
  const runningRelays = relays.data?.relays ?? null;
  const actions = useNotifierActions({
    notifiers: list,
    relays: runningRelays,
    onDeleted: close,
    // "Pause instead" in the delete confirmation: the form still holds the
    // notifier as enabled, so staying open would offer to switch it back on.
    onPaused: close,
  });

  const isNew = notifierId === undefined;
  const notifier = isNew ? null : (list.find((item) => item.id === notifierId) ?? null);

  let title = "Add notifier";
  let body;
  if (notifiers.data === undefined) {
    title = "Notifier";
    body = notifiers.isError ? (
      <Alert color="red" title="Could not load the notifier">
        {errorMessage(notifiers.error)}
      </Alert>
    ) : (
      <Center py="xl">
        <Loader aria-label="Loading the notifier" />
      </Center>
    );
  } else if (!isNew && notifier === null) {
    title = "Notifier not found";
    body = (
      <Stack align="flex-start">
        <Text size="sm">This notifier does not exist. It may have been deleted.</Text>
        <Button variant="default" onClick={close}>
          Back to the dashboard
        </Button>
      </Stack>
    );
  } else if (notifier?.type === "google_sheet") {
    title = notifier.name;
    body = (
      <GoogleSheetNotice
        notifier={notifier}
        onClose={close}
        onDelete={() => {
          actions.requestDelete(notifier);
        }}
      />
    );
  } else {
    if (notifier !== null) title = notifier.name;
    body = (
      // A webhook, or a new notifier: only a webhook can be added here. Another
      // type fails the typecheck on this line until it has a branch above.
      <WebhookForm
        // A different notifier is a different form: never carry values over.
        key={notifier?.id ?? "new"}
        notifier={notifier}
        allNotifiers={list}
        relays={runningRelays}
        debugOverrideActive={notifiers.data.debugOverrideActive}
        onSaved={close}
        onCancel={requestClose}
        onDirtyChange={setDirty}
        onDelete={
          notifier === null
            ? undefined
            : () => {
                actions.requestDelete(notifier);
              }
        }
      />
    );
  }

  return (
    <>
      <Drawer
        opened
        onClose={requestClose}
        position="right"
        size={isPhone ? "100%" : "md"}
        title={title}
        styles={{ title: { fontWeight: 600 } }}
      >
        {body}
      </Drawer>

      <Modal
        opened={confirmingDiscard}
        onClose={() => {
          setConfirmingDiscard(false);
        }}
        title="Discard your changes?"
        centered
      >
        <Stack>
          <Text size="sm">The changes in this form have not been saved.</Text>
          <Group justify="flex-end">
            <Button
              variant="default"
              onClick={() => {
                setConfirmingDiscard(false);
              }}
            >
              Keep editing
            </Button>
            <Button color="red" onClick={close}>
              Discard
            </Button>
          </Group>
        </Stack>
      </Modal>

      {actions.modals}
    </>
  );
}
