import { useState } from "react";

import { errorMessage } from "../api/client";
import { useDeleteNotifier, useUpdateNotifier } from "../api/queries/notifiers";
import type { Notifier, RelaySummary } from "../api/types";
import { DeleteNotifierModal, PauseNotifierModal } from "./ConfirmModals";
import { pauseAffectsWaitingTrades } from "./consequences";
import { relaysLeftWithoutNotifier } from "./relaysWithoutNotifier";

/** A pause or a delete the operator is asked to confirm before it is sent. */
type ActionToConfirm = { notifier: Notifier; action: "pause" | "delete" };

interface Options {
  notifiers: readonly Notifier[];
  /** Relays the instance runs; null while that is not known. */
  relays: readonly RelaySummary[] | null;
  /** Called after a notifier is deleted (e.g. to close its drawer). */
  onDeleted?: () => void;
  /**
   * Called after a notifier is paused (e.g. to close its drawer, whose form
   * would otherwise still hold it as enabled and switch it back on when saved).
   */
  onPaused?: () => void;
}

/**
 * Turning a notifier on or off and deleting it, with the confirmations those
 * need. Shared by the list and the drawer so both behave the same.
 *
 * Render `modals` once; call `toggle` / `requestDelete` from the controls.
 */
export function useNotifierActions({ notifiers, relays, onDeleted, onPaused }: Options) {
  const update = useUpdateNotifier();
  const remove = useDeleteNotifier();
  const [actionToConfirm, setActionToConfirm] = useState<ActionToConfirm | null>(null);
  // An error from a change made without a modal (switching a notifier on).
  const [inlineError, setInlineError] = useState<string | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);

  // What switching off or removing this notifier would leave undelivered.
  // Both take it out of the enabled set, so they leave the same relays without a notifier.
  const leftWithoutNotifierBy = (notifier: Notifier) =>
    relaysLeftWithoutNotifier(
      relays ?? [],
      notifiers,
      notifiers.filter((item) => item.id !== notifier.id),
    );

  const close = () => {
    setActionToConfirm(null);
    setModalError(null);
  };

  const setEnabled = (notifier: Notifier, enabled: boolean, inModal: boolean) => {
    setInlineError(null);
    setModalError(null);
    update.mutate(
      { id: notifier.id, patch: { type: notifier.type, enabled } },
      {
        onSuccess: () => {
          close();
          if (!enabled) onPaused?.();
        },
        onError: (error) => {
          const message = `Could not ${enabled ? "turn on" : "pause"} "${notifier.name}": ${errorMessage(error)}`;
          if (inModal) setModalError(message);
          else setInlineError(message);
        },
      },
    );
  };

  const toggle = (notifier: Notifier, enabled: boolean) => {
    const needsConfirmation =
      !enabled &&
      notifier.enabled &&
      (leftWithoutNotifierBy(notifier) !== null || pauseAffectsWaitingTrades(notifier));
    if (needsConfirmation) {
      setActionToConfirm({ notifier, action: "pause" });
      return;
    }
    setEnabled(notifier, enabled, false);
  };

  const requestDelete = (notifier: Notifier) => {
    setModalError(null);
    setActionToConfirm({ notifier, action: "delete" });
  };

  const confirmDelete = (notifier: Notifier) => {
    setModalError(null);
    remove.mutate(notifier.id, {
      onSuccess: () => {
        close();
        onDeleted?.();
      },
      onError: (error) => {
        setModalError(`Could not delete "${notifier.name}": ${errorMessage(error)}`);
      },
    });
  };

  let modals = null;
  if (actionToConfirm !== null) {
    const { notifier, action } = actionToConfirm;
    const withoutNotifier = notifier.enabled ? leftWithoutNotifierBy(notifier) : null;
    if (action === "pause") {
      modals = (
        <PauseNotifierModal
          notifier={notifier}
          withoutNotifier={withoutNotifier}
          isPending={update.isPending}
          error={modalError}
          onConfirm={() => {
            setEnabled(notifier, false, true);
          }}
          onClose={close}
        />
      );
    } else {
      modals = (
        <DeleteNotifierModal
          notifier={notifier}
          canPause={notifier.enabled}
          withoutNotifier={withoutNotifier}
          pending={remove.isPending ? "delete" : update.isPending ? "pause" : null}
          error={modalError}
          onDelete={() => {
            confirmDelete(notifier);
          }}
          onPause={() => {
            setEnabled(notifier, false, true);
          }}
          onClose={close}
        />
      );
    }
  }

  return {
    toggle,
    requestDelete,
    modals,
    /** Id of the notifier whose on/off change is in flight. */
    busyId: update.isPending ? update.variables.id : null,
    inlineError,
    clearInlineError: () => {
      setInlineError(null);
    },
  };
}
