import { useEffect, useState } from "react";

/**
 * Give the keyboard focus back to the control that opened this component.
 *
 * For a dialog that is mounted open and unmounted to close it: Mantine only
 * returns the focus of one that stays mounted. Nothing happens when the user
 * has moved the focus elsewhere, or when the control is gone.
 */
export function useFocusReturnOnUnmount() {
  const [opener] = useState(() => document.activeElement);
  useEffect(
    () => () => {
      // Once the dialog has left the page. StrictMode runs this too while the
      // dialog opens; the opener still has the focus then.
      window.setTimeout(() => {
        if (document.activeElement === document.body && opener instanceof HTMLElement) {
          opener.focus({ preventScroll: true });
        }
      });
    },
    [opener],
  );
}
