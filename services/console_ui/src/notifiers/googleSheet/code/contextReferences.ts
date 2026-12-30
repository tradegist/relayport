import { javascriptLanguage } from "@codemirror/lang-javascript";
import type { SyntaxNode, Tree } from "@lezer/common";

import type { ContextPath } from "./contextFields";
import { findKnownFields } from "./contextFields";

/** Reads what the user's code refers to, to complete and to check names. Never runs it. */

export interface CodeReferences {
  /**
   * The path a node of the code stands for: `$context.trade`, or `trade` after
   * `const { trade } = $context`. Null for anything else, and for a name the
   * code declares more than once.
   */
  findPath: (node: SyntaxNode) => ContextPath | null;
  /** The names the code gives to objects in `$context`. */
  namesOfPaths: () => Map<string, ContextPath>;
}

/** An empty array for `$context` itself, `null` for a variable that is something else. */
type Declaration = (() => ContextPath | null) | null;

export function readReferences(tree: Tree, code: string): CodeReferences {
  const textOf = (node: SyntaxNode) => code.slice(node.from, node.to);
  const declarations = new Map<string, Declaration>();
  const underWay = new Set<string>();

  const declare = (name: string, findPath: Declaration) => {
    // Twice, in two functions for example: which one is meant is not looked up.
    declarations.set(name, declarations.has(name) ? null : findPath);
  };

  const findPath = (node: SyntaxNode): ContextPath | null => {
    if (node.name === "VariableName") {
      const name = textOf(node);
      const declaration = declarations.get(name);
      if (declaration === undefined) return name === "$context" ? [] : null;
      if (declaration === null || underWay.has(name)) return null;
      underWay.add(name);
      const path = declaration();
      underWay.delete(name);
      return path;
    }
    if (node.name === "ParenthesizedExpression") {
      const inner = node.firstChild?.nextSibling;
      return inner ? findPath(inner) : null;
    }
    if (node.name !== "MemberExpression" || node.firstChild === null) return null;
    const parent = findPath(node.firstChild);
    if (parent === null) return null;
    const property = node.getChild("PropertyName");
    if (property !== null) return [...parent, textOf(property)];
    const key = node.lastChild?.prevSibling;
    if (key?.name === "Number") return [...parent, Number(textOf(key))];
    if (key?.name === "String") {
      try {
        // A text in double quotes, as "Insert" writes them. Others are left out.
        return [...parent, String(JSON.parse(textOf(key)))];
      } catch {
        return null;
      }
    }
    return null;
  };

  tree.iterate({
    enter: ({ node }) => {
      if (node.name !== "VariableDefinition") return;
      const name = textOf(node);
      const property = node.parent;
      if (property?.name === "PatternProperty" && property.parent?.name === "ObjectPattern") {
        const source = findAssignedValue(property.parent);
        const field = property.getChild("PropertyName");
        const fieldName = field === null ? name : textOf(field);
        declare(name, () => {
          const path = source === null ? null : findPath(source);
          return path === null ? null : [...path, fieldName];
        });
        return;
      }
      const source = property?.name === "VariableDeclaration" ? findAssignedValue(node) : null;
      declare(name, source === null ? null : () => findPath(source));
    },
  });

  return {
    findPath,
    namesOfPaths: () => {
      const names = new Map<string, ContextPath>([["$context", []]]);
      for (const [name, declaration] of declarations) {
        const path = declaration?.() ?? null;
        if (path === null) names.delete(name);
        else names.set(name, path);
      }
      return names;
    },
  };
}

/** The value in `const <definition> = <value>`. Null for a nested pattern or a parameter. */
function findAssignedValue(definition: SyntaxNode): SyntaxNode | null {
  if (definition.parent?.name !== "VariableDeclaration") return null;
  const equals = definition.nextSibling;
  return equals?.name === "Equals" ? equals.nextSibling : null;
}

export interface UnknownField {
  from: number;
  to: number;
  line: number;
  name: string;
  /** "$context", "the trade", … */
  owner: string;
}

const OWNERS: Readonly<Record<string, string>> = {
  "": "$context",
  trade: "the trade",
  "trade.option": "the option",
  relay: "the relay",
};

/**
 * The names the code reads that `$context` does not have. JavaScript gives
 * `undefined` for them, so their cell stays empty without an error. What is in
 * `raw` is up to the broker, and never reported.
 */
export function findUnknownFields(tree: Tree, code: string): UnknownField[] {
  const { findPath } = readReferences(tree, code);
  const unknown: UnknownField[] = [];
  const check = (path: ContextPath | null, property: SyntaxNode) => {
    if (path === null) return;
    const name = code.slice(property.from, property.to);
    const known = findKnownFields(path);
    // `toString` and the like: every object has them.
    if (known === null || known.has(name) || name in Object.prototype) return;
    unknown.push({
      from: property.from,
      to: property.to,
      line: code.slice(0, property.from).split("\n").length,
      name,
      owner: OWNERS[path.join(".")] ?? "$context",
    });
  };
  tree.iterate({
    enter: ({ node }) => {
      if (node.name === "MemberExpression") {
        const property = node.getChild("PropertyName");
        if (property !== null && node.firstChild !== null) {
          check(findPath(node.firstChild), property);
        }
      } else if (node.name === "PatternProperty" && node.parent?.name === "ObjectPattern") {
        const property = node.getChild("PropertyName") ?? node.getChild("VariableDefinition");
        const source = findAssignedValue(node.parent);
        if (property !== null && source !== null) check(findPath(source), property);
      }
    },
  });
  return unknown;
}

export function parseCode(code: string): Tree {
  return javascriptLanguage.parser.parse(code);
}
