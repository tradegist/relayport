import { Alert, Button, Center, Drawer, Loader, Stack, Text } from "@mantine/core";
import { useCallback, useState } from "react";
import { useNavigate, useParams } from "react-router";

import { errorMessage } from "../api/client";
import { useNotifiers } from "../api/queries/notifiers";
import { useRelays } from "../api/queries/relays";
import type { Notifier } from "../api/types";
import { useKeepFormBehindSignIn } from "../auth/keptForm";
import { DialogOverDrawerContext } from "../components/dialogOverDrawer";
import { DiscardChangesModal } from "../components/unsavedChanges/DiscardChangesModal";
import { useLeaveBlocker } from "../components/unsavedChanges/useLeaveBlocker";
import { useIsPhone } from "../components/useIsPhone";
import { GoogleSheetForm } from "./googleSheet/GoogleSheetForm";
import { findTypeOfSlug } from "./newNotifierRoutes";
import { NotifierTypePicker } from "./NotifierTypePicker";
import { useNotifierActions } from "./useNotifierActions";
import { WebhookForm } from "./webhook/WebhookForm";

const DRAWER_WIDTHS: Record<Notifier["type"], string | number> = {
  webhook: "md",
  // The code next to the fields it can use.
  google_sheet: 1100,
};

/** Whether the form holds code: it is then neither left by accident nor lost with the session. */
const HOLDS_CODE: Record<Notifier["type"], boolean> = {
  webhook: false,
  google_sheet: true,
};

/** Shown for the address of a form whose type this RelayPort does not offer. */
const UNAVAILABLE_TEXTS: Record<Notifier["type"], string> = {
  webhook: "Webhooks are not available on this RelayPort.",
  google_sheet:
    "Google Sheets are not available on this RelayPort. Its administrator has to set up Google first.",
};

/**
 * Add or edit a notifier. Rendered by the `/notifiers/new`,
 * `/notifiers/new/:newType` and `/notifiers/:notifierId` routes over the
 * dashboard, so the URL can be linked to and Back closes the drawer.
 */
export function NotifierDrawer() {
  const { notifierId, newType } = useParams();
  const navigate = useNavigate();
  const isPhone = useIsPhone();
  // Same query as the dashboard (shared cache). Paused: no refresh under a form.
  const notifiers = useNotifiers({ paused: true });
  const relays = useRelays();
  const [dirty, setDirty] = useState(false);
  const [confirmingDiscard, setConfirmingDiscard] = useState(false);
  /** Whether the form shows a dialog of its own over itself. */
  const [isFormDialogOpen, setIsFormDialogOpen] = useState(false);
  /** Called by the form. Without changes, or without a form, nothing is asked about them. */
  const handleDirtyChange = useCallback((isDirty: boolean) => {
    setDirty(isDirty);
    if (!isDirty) setConfirmingDiscard(false);
  }, []);

  const list = notifiers.data?.notifiers ?? [];
  const isNew = notifierId === undefined;
  const notifier = isNew ? null : (list.find((item) => item.id === notifierId) ?? null);
  const availableTypes = notifiers.data?.availableTypes ?? [];
  /** The type of the form to show. Null while the user has to choose one. */
  const type: Notifier["type"] | null = isNew
    ? (findTypeOfSlug(newType) ??
      (availableTypes.length === 1 ? (availableTypes[0] ?? null) : null))
    : (notifier?.type ?? null);

  const holdsUnsavedCode = dirty && type !== null && HOLDS_CODE[type];
  const leaveBlocker = useLeaveBlocker(holdsUnsavedCode);
  useKeepFormBehindSignIn(holdsUnsavedCode);

  const close = () => {
    leaveBlocker.allowLeaving();
    void navigate("/");
  };
  const requestClose = () => {
    if (dirty) setConfirmingDiscard(true);
    else close();
  };

  const runningRelays = relays.data?.relays ?? null;
  const actions = useNotifierActions({
    notifiers: list,
    relays: runningRelays,
    onDeleted: close,
    // "Pause instead" in the delete confirmation: the form still holds the
    // notifier as enabled, so staying open would offer to switch it back on.
    onPaused: close,
  });

  const isAskingToDiscard = confirmingDiscard || leaveBlocker.isBlocked;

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
  } else if (type === null) {
    body = <NotifierTypePicker availableTypes={availableTypes} />;
  } else if (isNew && !availableTypes.includes(type)) {
    body = (
      <Stack align="flex-start">
        <Text size="sm">{UNAVAILABLE_TEXTS[type]}</Text>
        <Button variant="default" onClick={close}>
          Back to the dashboard
        </Button>
      </Stack>
    );
  } else {
    if (notifier !== null) title = notifier.name;
    const formProps = {
      allNotifiers: list,
      relays: runningRelays,
      debugOverrideActive: notifiers.data.debugOverrideActive,
      onSaved: close,
      onCancel: requestClose,
      onDirtyChange: handleDirtyChange,
      onDelete:
        notifier === null
          ? undefined
          : () => {
              actions.requestDelete(notifier);
            },
    };
    // A different notifier is a different form: never carry values over.
    const key = notifier?.id ?? "new";
    switch (type) {
      case "webhook":
        body = (
          <WebhookForm
            key={key}
            notifier={notifier?.type === "webhook" ? notifier : null}
            {...formProps}
          />
        );
        break;
      case "google_sheet":
        if (notifier === null) title = "Add Google Sheet notifier";
        body = (
          <GoogleSheetForm
            key={key}
            notifier={notifier?.type === "google_sheet" ? notifier : null}
            {...formProps}
          />
        );
        break;
      default:
        // A new type fails the typecheck here until it has its form.
        throw new Error(`No form for the type ${String(type satisfies never)}`);
    }
  }

  return (
    <>
      <Drawer
        opened
        onClose={requestClose}
        // A dialog over the form takes the key for itself.
        closeOnEscape={!isAskingToDiscard && actions.modals === null && !isFormDialogOpen}
        position="right"
        size={isPhone ? "100%" : DRAWER_WIDTHS[type ?? "webhook"]}
        title={title}
        styles={{ title: { fontWeight: 600 } }}
      >
        <DialogOverDrawerContext value={setIsFormDialogOpen}>{body}</DialogOverDrawerContext>
      </Drawer>

      {isAskingToDiscard && (
        <DiscardChangesModal
          onKeepEditing={() => {
            setConfirmingDiscard(false);
            leaveBlocker.stay();
          }}
          onDiscard={leaveBlocker.isBlocked ? leaveBlocker.leave : close}
        />
      )}

      {actions.modals}
    </>
  );
}
