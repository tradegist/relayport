import type { ReactNode } from "react";

import classes from "./SwitchWithText.module.css";

interface SwitchWithTextProps {
  control: ReactNode;
  /** What the switch sets and means. */
  children: ReactNode;
}

/** A switch with its text next to it, or below it on a phone. */
export function SwitchWithText({ control, children }: SwitchWithTextProps) {
  return (
    <div className={classes.switchWithText}>
      {control}
      {children}
    </div>
  );
}
