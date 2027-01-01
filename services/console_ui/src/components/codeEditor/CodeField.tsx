import { Alert, Center, Code, Input, List, Loader, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";
import type { ReactNode, Ref } from "react";
import { lazy, Suspense, useId, useMemo, useState } from "react";

import type { CodeBoxHandle, FailedLine } from "./codeBox";
import { CODE_BOX_MIN_HEIGHT } from "./codeBox";
import { countBytes, MAX_CODE_BYTES } from "./codeSize";
import type { SeenContext } from "./contextPaths";
import type { UnknownField } from "./contextReferences";
import { PlainCodeBox } from "./PlainCodeBox";

// A file of its own, loaded with the first form that has this field. Without it the code can
// still be written.
const CodeEditor = lazy(() =>
  import("./CodeEditor").then(
    (module) => ({ default: module.CodeEditor }),
    () => ({ default: PlainCodeBox }),
  ),
);

/** The names that `$context` does not have, in words: the underline alone is not enough. */
function UnknownFields({ fields }: { fields: readonly UnknownField[] }) {
  if (fields.length === 0) return null;
  return (
    <Alert color="yellow" icon={<IconAlertTriangle />} role="status" p="xs">
      <List size="sm" listStyleType="none">
        {fields.map((field) => (
          <List.Item key={field.from} style={{ overflowWrap: "anywhere" }}>
            Line {field.line}: {field.owner} has no field <Code>{field.name}</Code>, so it is always
            empty.
          </List.Item>
        ))}
      </List>
    </Alert>
  );
}

/** The lines that failed, in words. */
function FailedLines({ id, lines }: { id: string; lines: readonly FailedLine[] }) {
  return (
    <div id={id}>
      {lines.map(({ line, note }) => (
        <Text key={`${line} ${note}`} size="sm" c="var(--mantine-color-error)">
          Line {line}: {note}
        </Text>
      ))}
    </div>
  );
}

const NO_FAILED_LINES: readonly FailedLine[] = [];

interface CodeFieldProps {
  /** To put the path of a field into the code. */
  ref?: Ref<CodeBoxHandle>;
  value: string;
  onChange: (code: string) => void;
  /** What the code must return. It depends on what the form does with it. */
  description: ReactNode;
  error?: ReactNode;
  /** The trades whose `raw` fields are suggested. */
  seenContexts: readonly SeenContext[];
  /** The lines of `value` that are known to have failed. */
  failedLines?: readonly FailedLine[];
}

/**
 * The field for the code a user writes against `$context`, in the form of any
 * notifier: the editor, its size, and the names in the code that do not exist.
 */
export function CodeField({
  ref,
  value,
  onChange,
  description,
  error,
  seenContexts,
  failedLines = NO_FAILED_LINES,
}: CodeFieldProps) {
  const id = useId();
  const [unknownFields, setUnknownFields] = useState<readonly UnknownField[]>([]);
  const markedLines = useMemo(() => failedLines.map(({ line }) => line), [failedLines]);
  return (
    <Stack gap="xs" miw={0}>
      <div>
        <Input.Label id={`${id}-label`} required labelElement="div">
          Code
        </Input.Label>
        <Input.Description id={`${id}-about`}>{description}</Input.Description>
      </div>
      <Suspense
        fallback={
          <Center h={CODE_BOX_MIN_HEIGHT}>
            <Loader size="sm" aria-label="Loading the code editor" />
          </Center>
        }
      >
        <CodeEditor
          ref={ref}
          value={value}
          onChange={onChange}
          onUnknownFieldsChange={setUnknownFields}
          labelledBy={`${id}-label`}
          describedBy={`${id}-about ${id}-size ${id}-error ${id}-failed`}
          isInvalid={error !== undefined && error !== null}
          seenContexts={seenContexts}
          failedLines={markedLines}
        />
      </Suspense>
      <Input.Error id={`${id}-error`} style={{ overflowWrap: "anywhere" }}>
        {error}
      </Input.Error>
      <Text size="xs" c="dimmed" id={`${id}-size`}>
        {countBytes(value).toLocaleString("en")} of {MAX_CODE_BYTES.toLocaleString("en")} bytes
      </Text>
      <FailedLines id={`${id}-failed`} lines={failedLines} />
      <UnknownFields fields={unknownFields} />
    </Stack>
  );
}
