import type { Completion, CompletionContext, CompletionResult } from "@codemirror/autocomplete";
import type { SyntaxNode, Tree } from "@lezer/common";

import { shortenText, showControlCharacters } from "../untrustedText";
import type { ContextPath, FieldDescription } from "./contextFields";
import { canBeMissing, findKnownFields, isInRaw } from "./contextFields";
import type { SeenContext } from "./contextPaths";
import { findSeenNames, toStepCode } from "./contextPaths";
import { parseCode, readReferences } from "./contextReferences";

/** Where text is text: nothing is suggested in it. */
const TEXT_NODES = new Set(["String", "TemplateString", "LineComment", "BlockComment", "RegExp"]);
const MAX_LABEL_CHARACTERS = 80;

/** The expression that ends at *position*, right before a dot. */
function findExpressionEndingAt(tree: Tree, position: number): SyntaxNode {
  let node = tree.resolveInner(position, -1);
  while (
    node.parent?.to === position &&
    (node.parent.name === "MemberExpression" || node.parent.name === "ParenthesizedExpression")
  ) {
    node = node.parent;
  }
  return node;
}

function describeKnownField(name: string, field: FieldDescription, index: number): Completion {
  return {
    label: name,
    type: "property",
    detail: field.canBeEmpty ? `${field.kind}, can be empty` : field.kind,
    info: field.about,
    // In the order of the interface, which starts with what is used most.
    boost: 50 - index,
  };
}

function describeSeenField(name: string, seenIn: readonly string[], index: number): Completion {
  return {
    label: shortenText(showControlCharacters(name), MAX_LABEL_CHARACTERS),
    type: "property",
    detail: seenIn.join(", "),
    info: `Seen in: ${seenIn.join(", ")}. Trades of another broker or source may not have it.`,
    boost: Math.max(50 - index, -99),
  };
}

/** Suggests what `$context` holds, and what was seen in `raw`. *getSeen* gives the trades. */
export function completeContext(getSeen: () => readonly SeenContext[]) {
  return (context: CompletionContext): CompletionResult | null => {
    const code = context.state.doc.toString();
    const word = context.matchBefore(/[\w$]*/);
    const from = word?.from ?? context.pos;
    const tree = parseCode(code);
    if (TEXT_NODES.has(tree.resolveInner(from, -1).name)) return null;
    const references = readReferences(tree, code);

    const dot = /\??\.\s*$/.exec(code.slice(0, from));
    if (dot === null) {
      if (from === context.pos && !context.explicit) return null;
      return {
        from,
        options: [...references.namesOfPaths()].map(([name, path]) => ({
          label: name,
          type: "variable",
          detail: path.length === 0 ? "what your code can read" : ["$context", ...path].join("."),
        })),
        validFor: /^[\w$]*$/,
      };
    }

    const path = references.findPath(findExpressionEndingAt(tree, dot.index));
    if (path === null) return null;
    const known = findKnownFields(path);
    const steps: [string, Completion][] =
      known !== null
        ? [...known].map(([name, field], index) => [name, describeKnownField(name, field, index)])
        : isInRaw(path)
          ? [...findSeenNames(getSeen(), path)].map(([name, seenIn], index) => [
              name,
              describeSeenField(name, seenIn, index),
            ])
          : [];
    if (steps.length === 0) return null;
    return {
      from,
      options: steps.map(([name, completion]) => ({
        ...completion,
        apply: (view, _completion, _from, to) => {
          // From the dot on: a name can need quotes, and a parent that can be missing a `?.`.
          const isOptional = dot[0].startsWith("?") || isMissable(path);
          const insert = toStepCode(name, isOptional);
          view.dispatch({
            changes: { from: dot.index, to, insert },
            selection: { anchor: dot.index + insert.length },
            userEvent: "input.complete",
          });
        },
      })),
      validFor: /^[\w$]*$/,
    };
  };
}

function isMissable(path: ContextPath): boolean {
  return path.length > 0 && canBeMissing(path);
}
