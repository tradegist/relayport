import { Stack, Text, Textarea } from "@mantine/core";
import { useImperativeHandle, useRef } from "react";

import type { CodeBoxProps } from "./codeBox";
import { VISIBLE_CODE_LINES } from "./codeBox";
import { fitIntoCode } from "./contextPaths";

/** Stands in for the editor when the browser could not load it. */
export function PlainCodeBox({
  ref,
  value,
  onChange,
  labelledBy,
  describedBy,
  isInvalid,
}: CodeBoxProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  useImperativeHandle(ref, () => ({
    insertPath: (pathCode) => {
      const textarea = textareaRef.current;
      if (textarea === null) return;
      const { selectionStart: from, selectionEnd: to } = textarea;
      const inserted = fitIntoCode(pathCode, value.slice(0, from), value.slice(to));
      onChange(value.slice(0, from) + inserted + value.slice(to));
      textarea.focus();
      // Once React has written the new value.
      window.requestAnimationFrame(() => {
        textarea.setSelectionRange(from + inserted.length, from + inserted.length);
      });
    },
    showLine: (line) => {
      const textarea = textareaRef.current;
      if (textarea === null) return;
      // The box's own text, where every line break is one character, also when `value` has "\r\n".
      const linesBefore = textarea.value.split("\n").slice(0, line - 1);
      const start = linesBefore.reduce((length, text) => length + text.length + 1, 0);
      textarea.focus();
      textarea.setSelectionRange(start, start);
    },
  }));
  return (
    <Stack gap={4}>
      <Textarea
        ref={textareaRef}
        value={value}
        onChange={(event) => {
          onChange(event.currentTarget.value);
        }}
        aria-labelledby={labelledBy}
        aria-describedby={describedBy}
        error={isInvalid}
        rows={VISIBLE_CODE_LINES}
        spellCheck={false}
        autoCapitalize="none"
        autoCorrect="off"
        autoComplete="off"
        styles={{ input: { fontFamily: "var(--mantine-font-family-monospace)" } }}
      />
      <Text size="xs" c="dimmed">
        The code editor could not be loaded, so nothing is suggested while you type. You can write
        your code here all the same, or save it elsewhere and reload the page.
      </Text>
    </Stack>
  );
}
