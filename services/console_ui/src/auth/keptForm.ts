import { createContext, useContext, useEffect } from "react";

/** Set by `RequireSession`: whether the page holds a form to keep when the session ends. */
export const KeepFormContext = createContext<(isKept: boolean) => void>(() => undefined);

/**
 * Keep the open form when the session ends, while *isKept*: the sign-in covers
 * it, and the same user finds it as they left it. For a form that holds more
 * than a few fields, such as code.
 */
export function useKeepFormBehindSignIn(isKept: boolean): void {
  const setIsKept = useContext(KeepFormContext);
  useEffect(() => {
    setIsKept(isKept);
    return () => {
      setIsKept(false);
    };
  }, [isKept, setIsKept]);
}
