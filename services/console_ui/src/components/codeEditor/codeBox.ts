import type { Ref } from "react";

import type { SeenContext } from "./contextPaths";
import type { UnknownField } from "./contextReferences";

/** How many lines the code box has room for before it grows. */
export const VISIBLE_CODE_LINES = 18;

/** The height of that many lines in the editor: its line height, and its padding above and below. */
export const CODE_BOX_MIN_HEIGHT = `calc(${VISIBLE_CODE_LINES} * 1.4 * var(--mantine-font-size-sm) + 8px)`;

/** What the rest of the form can do with the code box. */
export interface CodeBoxHandle {
  /** Put the code of a path where the cursor is, and go back to the code. */
  insertPath: (pathCode: string) => void;
  /** Scroll to a line, counted from 1, and put the cursor there. */
  showLine: (line: number) => void;
}

/** A line of the code that is known to have failed. */
export interface FailedLine {
  /** Counted from 1. */
  line: number;
  /** What is known about it, in words: the mark alone is not enough. */
  note: string;
}

/** The same for the editor and for the plain box that stands in for it. */
export interface CodeBoxProps {
  ref?: Ref<CodeBoxHandle>;
  value: string;
  onChange: (value: string) => void;
  /** The names in the code that `$context` does not have. Only the editor looks for them. */
  onUnknownFieldsChange: (fields: readonly UnknownField[]) => void;
  /** Ids of the elements that name and describe the box. */
  labelledBy: string;
  describedBy: string;
  isInvalid: boolean;
  /** The trades whose `raw` fields are suggested. */
  seenContexts: readonly SeenContext[];
  /** The lines to mark, counted from 1. Only the editor marks them. */
  failedLines: readonly number[];
}

/** Where the cursor starts: in the last list of the code, after its last value. */
export function findFirstCursor(code: string): number {
  const end = code.lastIndexOf("]");
  return end === -1 ? code.length : code.slice(0, end).trimEnd().length;
}
