import { Anchor, Button, Code, List, Modal, Stack, Text } from "@mantine/core";
import { use, useState } from "react";

import type { NotifierCodeError } from "../../api/types";
import { useEscapeBeforeDrawer } from "../../components/dialogOverDrawer";
import { relativeAge } from "../../components/status/Freshness";
import { useFocusReturnOnUnmount } from "../../components/useFocusReturnOnUnmount";
import { shortenText, showControlCharacters } from "../../components/codeEditor/untrustedText";
import { endWithDot } from "../format";
import { CodeInFormContext } from "./codeInForm";
import { findLineOfLastError } from "./failedLines";

type StackFrame = NotifierCodeError["stack"][number];

const MAX_SHOWN_LINE_CHARACTERS = 200;

const WRAPPED = { overflowWrap: "anywhere", whiteSpace: "pre-wrap" } as const;

function describeFrame({ functionName, line }: StackFrame): string {
  return functionName === null ? `Line ${line}` : `Line ${line}, in ${functionName}()`;
}

interface CodeErrorModalProps {
  error: NotifierCodeError;
  now: number;
  onClose: () => void;
}

/** The last error of the code: what failed, what the code threw, and the lines that led to it. */
function CodeErrorModal({ error, now, onClose }: CodeErrorModalProps) {
  useEscapeBeforeDrawer();
  useFocusReturnOnUnmount();
  const codeInForm = use(CodeInFormContext);
  const lineInForm = codeInForm === null ? null : findLineOfLastError(error, codeInForm.code);
  const textOfLine = new Map(error.codeLines.map(({ line, text }) => [line, text.trim()]));
  const lines =
    error.stack.length === 0 && error.line !== null
      ? [{ functionName: null, line: error.line }]
      : error.stack;
  return (
    <Modal opened onClose={onClose} title="Last error of the code" centered size="lg">
      <Stack gap="sm">
        <Text size="sm" style={WRAPPED}>
          {endWithDot(error.whatFailed)}{" "}
          <Text span c="dimmed" inherit>
            {relativeAge(Date.parse(error.at), now)}
          </Text>
        </Text>
        <Code block style={WRAPPED}>
          {error.message}
        </Code>
        {lines.length > 0 && (
          <>
            <Text size="sm">
              {lines.length === 1
                ? "Where it happened:"
                : "Where it happened, and the calls that led there:"}
            </Text>
            <List type="ordered" size="sm" aria-label="Lines of the code">
              {lines.map((frame, index) => {
                const text = textOfLine.get(frame.line);
                return (
                  <List.Item key={index} style={WRAPPED}>
                    {describeFrame(frame)}
                    {text !== undefined && (
                      <>
                        :{" "}
                        <Code>
                          {shortenText(showControlCharacters(text), MAX_SHOWN_LINE_CHARACTERS)}
                        </Code>
                      </>
                    )}
                  </List.Item>
                );
              })}
            </List>
            <Text size="xs" c="dimmed">
              This is the code that ran. You may have changed it since.
            </Text>
            {codeInForm !== null && lineInForm !== null && (
              <Button
                variant="default"
                style={{ alignSelf: "flex-start" }}
                onClick={() => {
                  onClose();
                  // The focus is then in the code, and not given back to the link.
                  codeInForm.showLine(lineInForm);
                }}
              >
                Show in the code
              </Button>
            )}
          </>
        )}
      </Stack>
    </Modal>
  );
}

interface LastCodeErrorLinkProps {
  error: NotifierCodeError;
  now: number;
}

/** Opens the last error of a notifier's code. Nothing of it is shown before: it can quote a trade. */
export function LastCodeErrorLink({ error, now }: LastCodeErrorLinkProps) {
  const [isOpen, setIsOpen] = useState(false);
  return (
    <>
      <Anchor
        component="button"
        type="button"
        inherit
        onClick={() => {
          setIsOpen(true);
        }}
      >
        See the last error of the code
      </Anchor>
      {isOpen && (
        <CodeErrorModal
          error={error}
          now={now}
          onClose={() => {
            setIsOpen(false);
          }}
        />
      )}
    </>
  );
}
