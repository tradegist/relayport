import { createContext, useContext, useEffect } from "react";

/** Told by a dialog that a form in a drawer opens over itself, when it opens and closes. */
export const DialogOverDrawerContext = createContext<(isOpen: boolean) => void>(() => undefined);

/**
 * Leave the Escape key to this dialog, for as long as it is mounted.
 *
 * For a dialog rendered inside the form of a drawer: the drawer hears the key
 * first, and would close with the form.
 */
export function useEscapeBeforeDrawer(): void {
  const setDialogOpen = useContext(DialogOverDrawerContext);
  useEffect(() => {
    setDialogOpen(true);
    return () => {
      setDialogOpen(false);
    };
  }, [setDialogOpen]);
}
