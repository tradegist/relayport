import type { UserCodeContext } from "../../../api/types";
import { showControlCharacters } from "../untrustedText";
import type { ContextPath } from "./contextFields";
import { canBeMissing, findKnownFields } from "./contextFields";

const IDENTIFIER = /^[A-Za-z_$][\w$]*$/;

/**
 * One step of a path as code, for what comes after its parent. A name comes
 * from a broker: one that is no identifier is quoted, so it stays a name.
 */
export function toStepCode(step: string | number, isParentMissable: boolean): string {
  if (typeof step === "string" && IDENTIFIER.test(step)) {
    return isParentMissable ? `?.${step}` : `.${step}`;
  }
  const key = typeof step === "number" ? `${step}` : showControlCharacters(JSON.stringify(step));
  return isParentMissable ? `?.[${key}]` : `[${key}]`;
}

/** `$context.trade.option?.strike`. Always from `$context`, whatever else the code declares. */
export function toPathCode(path: ContextPath): string {
  return path.reduce<string>(
    (code, step, index) => code + toStepCode(step, index > 0 && canBeMissing(path.slice(0, index))),
    "$context",
  );
}

/**
 * *pathCode* as it goes between *before* and *after* in the code: separated by
 * a comma from a value it would otherwise run into, and on a line of its own in
 * a list that has one value per line.
 */
export function fitIntoCode(pathCode: string, before: string, after: string): string {
  const followsValue =
    /[\w$)\]}"'`]$/.test(before.trimEnd()) && !/\breturn$/.test(before.trimEnd());
  const precedesValue = /^[\w$("'`[{]/.test(after.trimStart());
  const indent = /^[ \t]*(\n|$)/.test(after)
    ? /[[,][ \t]*\n([ \t]+)\S.*$/.exec(before)?.[1]
    : undefined;
  const separator = indent === undefined ? ", " : `,\n${indent}`;
  return `${followsValue ? separator : ""}${pathCode}${precedesValue ? ", " : ""}`;
}

export interface ContextValue {
  path: ContextPath;
  /** Never a list or an object that holds anything. */
  value: unknown;
}

function isObject(value: unknown): value is object {
  return typeof value === "object" && value !== null;
}

/** Every single value of *context*, in the order the interface describes them. */
export function listContextValues(context: UserCodeContext): ContextValue[] {
  const values: ContextValue[] = [];
  const visit = (value: unknown, path: ContextPath): void => {
    const known = findKnownFields(path);
    if (known !== null) {
      // An empty `option` too: its fields are what a user can put in a cell.
      const entries = new Map(isObject(value) ? Object.entries(value) : []);
      for (const name of known.keys()) visit(entries.get(name) ?? null, [...path, name]);
      return;
    }
    const entries: [string | number, unknown][] = Array.isArray(value)
      ? value.map((item, index) => [index, item])
      : isObject(value)
        ? Object.entries(value)
        : [];
    if (entries.length === 0) values.push({ path, value });
    for (const [step, item] of entries) visit(item, [...path, step]);
  };
  visit(context, []);
  return values;
}

/** What a preview or the list of fields can show, and where it came from. */
export interface SeenContext {
  /** "IBKR · flex", or "IBKR · flex (sample)". */
  label: string;
  context: UserCodeContext;
}

/** The names found at *path* in *seen*, each with the labels of where it was. */
export function findSeenNames(
  seen: readonly SeenContext[],
  path: ContextPath,
): ReadonlyMap<string, readonly string[]> {
  // A Map: a name comes from a broker, and could be one that objects have.
  const names = new Map<string, string[]>();
  for (const { label, context } of seen) {
    let value: unknown = context;
    for (const step of path) {
      value = isObject(value) ? new Map(Object.entries(value)).get(String(step)) : undefined;
    }
    if (!isObject(value) || Array.isArray(value)) continue;
    for (const name of Object.keys(value)) {
      const labels = names.get(name);
      if (labels === undefined) names.set(name, [label]);
      else if (!labels.includes(label)) labels.push(label);
    }
  }
  return names;
}
