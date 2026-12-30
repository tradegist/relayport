import {
  autocompletion,
  closeBrackets,
  closeBracketsKeymap,
  completionKeymap,
  completionStatus,
} from "@codemirror/autocomplete";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { javascriptLanguage } from "@codemirror/lang-javascript";
import { bracketMatching, HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import type { Extension } from "@codemirror/state";
import { Compartment, EditorState, RangeSetBuilder } from "@codemirror/state";
import type { DecorationSet, ViewUpdate } from "@codemirror/view";
import {
  Decoration,
  drawSelection,
  EditorView,
  keymap,
  lineNumbers,
  ViewPlugin,
} from "@codemirror/view";
import { tags } from "@lezer/highlight";
import { useEffect, useImperativeHandle, useRef } from "react";

import type { CodeBoxProps } from "./codeBox";
import { CODE_BOX_MIN_HEIGHT, findFirstCursor } from "./codeBox";
import { completeContext } from "./contextCompletion";
import { fitIntoCode } from "./contextPaths";
import type { UnknownField } from "./contextReferences";
import { findUnknownFields, parseCode } from "./contextReferences";

const MONOSPACE = "var(--mantine-font-family-monospace)";

// Mantine's variables: they follow the light and the dark theme by themselves.
const appearance = EditorView.theme({
  "&": {
    fontSize: "var(--mantine-font-size-sm)",
    color: "var(--mantine-color-text)",
    backgroundColor: "var(--mantine-color-body)",
    border: "1px solid var(--mantine-color-default-border)",
    borderRadius: "var(--mantine-radius-default)",
  },
  "&.cm-focused": { outline: "2px solid var(--mantine-primary-color-filled)" },
  "&:has([aria-invalid=true])": { borderColor: "var(--mantine-color-error)" },
  ".cm-scroller": { fontFamily: MONOSPACE, minHeight: CODE_BOX_MIN_HEIGHT, maxHeight: "480px" },
  ".cm-content": { caretColor: "var(--mantine-color-text)" },
  ".cm-cursor": { borderLeftColor: "var(--mantine-color-text)" },
  ".cm-gutters": {
    color: "var(--mantine-color-dimmed)",
    backgroundColor: "transparent",
    border: "none",
  },
  "&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground, .cm-selectionBackground":
    { backgroundColor: "var(--mantine-primary-color-light-hover)" },
  "&.cm-focused .cm-matchingBracket": {
    backgroundColor: "var(--mantine-color-default-hover)",
    outline: "1px solid var(--mantine-color-default-border)",
  },
  ".cm-unknownField": {
    textDecoration: "underline wavy var(--mantine-color-error)",
    textUnderlineOffset: "3px",
  },
  ".cm-tooltip": {
    color: "var(--mantine-color-text)",
    backgroundColor: "var(--mantine-color-body)",
    border: "1px solid var(--mantine-color-default-border)",
    borderRadius: "var(--mantine-radius-default)",
    overflow: "hidden",
  },
  ".cm-tooltip.cm-tooltip-autocomplete > ul": { fontFamily: MONOSPACE, maxWidth: "80vw" },
  ".cm-tooltip.cm-tooltip-autocomplete > ul > li": { padding: "4px 8px" },
  ".cm-tooltip.cm-tooltip-autocomplete > ul > li[aria-selected]": {
    color: "var(--mantine-primary-color-contrast)",
    backgroundColor: "var(--mantine-primary-color-filled)",
  },
  ".cm-completionDetail": { fontStyle: "normal", opacity: 0.8 },
  ".cm-completionInfo": { padding: "8px", maxWidth: "280px" },
  // On a phone there is no room for it next to the list, which it would cover.
  "@media (max-width: 48em)": { ".cm-completionInfo": { display: "none" } },
});

const highlighting = HighlightStyle.define([
  { tag: tags.keyword, color: "var(--mantine-color-violet-text)" },
  { tag: [tags.string, tags.regexp], color: "var(--mantine-color-teal-text)" },
  { tag: [tags.number, tags.bool, tags.null], color: "var(--mantine-color-orange-text)" },
  { tag: tags.propertyName, color: "var(--mantine-color-blue-text)" },
  { tag: tags.comment, color: "var(--mantine-color-dimmed)" },
]);

/** What assistive technology reads of the box. It changes while the editor stays. */
const accessibility = new Compartment();

/**
 * While suggestions are open, Escape closes them only. Mantine's drawer hears
 * the key before the editor does, and leaves it alone for this attribute.
 */
const keepsEscape = EditorView.contentAttributes.of((view): Record<string, string> =>
  completionStatus(view.state) === null ? {} : { "data-mantine-stop-propagation": "true" },
);

const unknownField = Decoration.mark({ class: "cm-unknownField" });

function underline(fields: readonly UnknownField[]): DecorationSet {
  const underlines = new RangeSetBuilder<Decoration>();
  for (const { from, to } of fields) underlines.add(from, to, unknownField);
  return underlines.finish();
}

function findUnknownFieldsOf(state: EditorState): UnknownField[] {
  const code = state.doc.toString();
  return findUnknownFields(parseCode(code), code).sort((a, b) => a.from - b.from);
}

const unknownFieldUnderlines = ViewPlugin.fromClass(
  class {
    decorations: DecorationSet;

    constructor(view: EditorView) {
      this.decorations = underline(findUnknownFieldsOf(view.state));
    }

    update(update: ViewUpdate) {
      if (update.docChanged) this.decorations = underline(findUnknownFieldsOf(update.state));
    }
  },
  { decorations: (plugin) => plugin.decorations },
);

/**
 * The code box with suggestions and colours. Loaded only when a sheet form is
 * open (`CodeField`): it is most of the size of the form.
 */
export function CodeEditor({
  ref,
  value,
  onChange,
  onUnknownFieldsChange,
  labelledBy,
  describedBy,
  isInvalid,
  seenContexts,
}: CodeBoxProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  /** Of the view that was removed: a form hidden behind the sign-in gets its undo history back. */
  const lastStateRef = useRef<EditorState | null>(null);

  // The editor lives longer than one render: it reads the current ones.
  const latest = useRef({ value, onChange, onUnknownFieldsChange, seenContexts });
  useEffect(() => {
    latest.current = { value, onChange, onUnknownFieldsChange, seenContexts };
  }, [value, onChange, onUnknownFieldsChange, seenContexts]);

  useEffect(() => {
    if (containerRef.current === null) return;
    const code = latest.current.value;
    const extensions: Extension = [
      lineNumbers(),
      history(),
      drawSelection(),
      bracketMatching(),
      closeBrackets(),
      javascriptLanguage,
      syntaxHighlighting(highlighting),
      autocompletion({
        override: [completeContext(() => latest.current.seenContexts)],
        icons: false,
      }),
      // Tab is left alone: it moves on to the next control.
      keymap.of([...closeBracketsKeymap, ...completionKeymap, ...defaultKeymap, ...historyKeymap]),
      EditorView.lineWrapping,
      EditorView.updateListener.of((update) => {
        if (!update.docChanged) return;
        latest.current.onChange(update.state.doc.toString());
        latest.current.onUnknownFieldsChange(findUnknownFieldsOf(update.state));
      }),
      unknownFieldUnderlines,
      keepsEscape,
      accessibility.of([]),
      appearance,
    ];
    const lastState = lastStateRef.current;
    const view = new EditorView({
      parent: containerRef.current,
      state:
        lastState?.doc.toString() === code
          ? lastState
          : EditorState.create({
              doc: code,
              selection: { anchor: findFirstCursor(code) },
              extensions,
            }),
    });
    viewRef.current = view;
    latest.current.onUnknownFieldsChange(findUnknownFieldsOf(view.state));
    return () => {
      lastStateRef.current = view.state;
      viewRef.current = null;
      view.destroy();
    };
  }, []);

  // A value that did not come from typing. The editor holds every line break as "\n".
  useEffect(() => {
    const view = viewRef.current;
    if (view === null || view.state.doc.toString() === value.replace(/\r\n?/g, "\n")) return;
    view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: value } });
  }, [value]);

  useEffect(() => {
    viewRef.current?.dispatch({
      effects: accessibility.reconfigure(
        EditorView.contentAttributes.of({
          "aria-labelledby": labelledBy,
          "aria-describedby": describedBy,
          "aria-invalid": String(isInvalid),
        }),
      ),
    });
  }, [labelledBy, describedBy, isInvalid]);

  useImperativeHandle(ref, () => ({
    insertPath: (pathCode) => {
      const view = viewRef.current;
      if (view === null) return;
      const { from, to } = view.state.selection.main;
      const code = view.state.doc.toString();
      const insert = fitIntoCode(pathCode, code.slice(0, from), code.slice(to));
      view.dispatch({
        changes: { from, to, insert },
        selection: { anchor: from + insert.length },
        // Not at an edge, where the title of the drawer covers it.
        effects: EditorView.scrollIntoView(from + insert.length, { y: "center" }),
        userEvent: "input",
      });
      view.focus();
    },
  }));

  return <div ref={containerRef} />;
}
