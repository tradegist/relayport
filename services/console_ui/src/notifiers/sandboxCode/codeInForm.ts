import { createContext } from "react";

/** The code as it is in the form now, for what is shown elsewhere in that form. */
export interface CodeInForm {
  code: string;
  /** Scroll to a line of it, counted from 1, and put the cursor there. */
  showLine: (line: number) => void;
}

/** Null outside a form with code. */
export const CodeInFormContext = createContext<CodeInForm | null>(null);
