import { Button } from "@mantine/core";

import { DiscardChangesModal } from "../components/unsavedChanges/DiscardChangesModal";
import { useLeaveBlocker } from "../components/unsavedChanges/useLeaveBlocker";
import { SignInForm } from "./SignInForm";

/** Shown in place of a form with unsaved changes once its session has ended. */
export function SessionEndedCover({ onDiscard }: { onDiscard: () => void }) {
  // The form's own blocker is off while it is hidden.
  const leaveBlocker = useLeaveBlocker(true);
  return (
    <>
      <SignInForm description="Your session has ended. Sign in to continue. Your changes are still here.">
        <Button variant="subtle" color="red" onClick={onDiscard}>
          Discard changes
        </Button>
      </SignInForm>
      {leaveBlocker.isBlocked && (
        <DiscardChangesModal
          onKeepEditing={leaveBlocker.stay}
          onDiscard={() => {
            leaveBlocker.leave();
            // The form is left: the cover that says it is still here goes with it.
            onDiscard();
          }}
        />
      )}
    </>
  );
}
