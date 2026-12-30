import {
  Alert,
  Button,
  Center,
  Code,
  Collapse,
  Group,
  Input,
  List,
  Loader,
  Stack,
  Text,
} from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";
import { IconAlertTriangle, IconPlayerPlay } from "@tabler/icons-react";
import { lazy, Suspense, useCallback, useId, useMemo, useRef, useState } from "react";

import { errorMessage, errorMessageWithWait, isApiError } from "../../api/client";
import { usePreview, usePreviewTrades } from "../../api/queries/sandboxCode";
import type {
  PreviewTradesResponse,
  RelayId,
  RelaySummary,
  SandboxCodePreviewRequest,
} from "../../api/types";
import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import { useIsPhone } from "../../components/useIsPhone";
import { relaysOf } from "../form";
import type { CodeBoxHandle } from "./code/codeBox";
import { CODE_BOX_MIN_HEIGHT } from "./code/codeBox";
import type { UnknownField } from "./code/contextReferences";
import { PlainCodeBox } from "./code/PlainCodeBox";
import classes from "./ColumnsFields.module.css";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import { countBytes, findCodeProblem, MAX_CODE_BYTES } from "./googleSheetValues";
import { KeptTradesSwitches } from "./KeptTradesSwitches";
import { PreviewResults } from "./PreviewResults";
import type { SeenTrade } from "./seenTrades";
import { findRelaysInScope, listSeenTrades } from "./seenTrades";
import { TradeFields } from "./TradeFields";

// A file of its own, loaded with this form only. Without it the code can still be written.
const CodeEditor = lazy(() =>
  import("./code/CodeEditor").then(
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

/** Empty while they are not loaded. The same list until something in it changes. */
function useSeenTrades(
  trades: PreviewTradesResponse | undefined,
  /** The scope as JSON: the form makes a new array on every change. */
  scopeKey: string,
  relays: readonly RelaySummary[] | null,
): readonly SeenTrade[] {
  return useMemo(() => {
    if (trades === undefined) return [];
    const scope = JSON.parse(scopeKey) as RelayId[] | null;
    return listSeenTrades(trades, scope, relays ?? []);
  }, [trades, scopeKey, relays]);
}

interface ColumnsFieldsProps {
  form: UseFormReturnType<GoogleSheetFormValues>;
  /** Relays the instance runs; null while that is not known. */
  relays: readonly RelaySummary[] | null;
}

/** The code that makes the cells of a row, what it can read, and a try without the sheet. */
export function ColumnsFields({ form, relays }: ColumnsFieldsProps) {
  const isPhone = useIsPhone();
  const id = useId();
  const codeBoxRef = useRef<CodeBoxHandle>(null);
  const [showsFields, setShowsFields] = useState(false);
  const [unknownFields, setUnknownFields] = useState<readonly UnknownField[]>([]);
  const trades = usePreviewTrades();
  const preview = usePreview();
  /** What the shown preview ran. */
  const previewed = preview.variables;

  const { sandboxCode } = form.values;
  const scope = relaysOf(form.values);
  const scopeKey = JSON.stringify(scope);
  const seenTrades = useSeenTrades(trades.data, scopeKey, relays);
  const runningRelays = relays ?? [];
  const relaysInScope = trades.data === undefined ? [] : findRelaysInScope(trades.data, scope);
  const hasLatestTrade = seenTrades.some((trade) => !trade.isSample);

  const insertPath = useCallback((pathCode: string) => {
    codeBoxRef.current?.insertPath(pathCode);
  }, []);

  const runPreview = () => {
    const problem = findCodeProblem(sandboxCode);
    if (problem !== null) {
      form.setFieldError("sandboxCode", problem);
      return;
    }
    const request: SandboxCodePreviewRequest = { sandboxCode, relays: scope };
    preview.mutate(request, {
      onError: (error) => {
        const message = isApiError(error) ? error.fields.sandboxCode : undefined;
        if (message !== undefined) form.setFieldError("sandboxCode", message);
      },
    });
  };

  const previewError = preview.error;
  const isPreviewErrorShown =
    previewError !== null &&
    // On its field, or behind the sign-in.
    !(
      isApiError(previewError) &&
      (previewError.fields.sandboxCode !== undefined || previewError.status === 401)
    );

  let changedSincePreview = null;
  if (previewed !== undefined && previewed.sandboxCode !== sandboxCode) {
    changedSincePreview = "The code changed since this preview. Run it again.";
  } else if (previewed !== undefined && JSON.stringify(previewed.relays) !== scopeKey) {
    changedSincePreview = "The relays changed since this preview. Run it again.";
  }

  const codeError = form.errors.sandboxCode;
  const codeBoxProps = {
    ref: codeBoxRef,
    value: sandboxCode,
    onChange: (code: string) => {
      form.setFieldValue("sandboxCode", code);
    },
    onUnknownFieldsChange: setUnknownFields,
    labelledBy: `${id}-label`,
    describedBy: `${id}-about ${id}-size ${id}-error`,
    isInvalid: codeError !== undefined && codeError !== null,
    seenContexts: seenTrades,
  };

  let fields;
  if (trades.data === undefined) {
    fields = trades.isError ? (
      <Alert color="red" title="Could not load your trades.">
        <Stack gap="sm" align="flex-start">
          <Text size="sm">{errorMessage(trades.error)}</Text>
          <Button
            variant="default"
            size="xs"
            loading={trades.isFetching}
            onClick={() => void trades.refetch()}
          >
            Try again
          </Button>
        </Stack>
      </Alert>
    ) : (
      <Center py="xl">
        <Loader size="sm" aria-label="Loading your trades" />
      </Center>
    );
  } else {
    const keepsNone =
      relaysInScope.length > 0 && relaysInScope.every((relay) => !relay.keepsLatestTrade);
    fields = (
      <Stack gap="sm">
        {!hasLatestTrade && (
          <Text size="sm" c="dimmed">
            {keepsNone
              ? "RelayPort does not keep your latest trades. "
              : "No trade received yet. You can use the samples below. "}
            The samples are invented: the fields of <Code>raw</Code> can differ in your own trades.
          </Text>
        )}
        <TradeFields trades={seenTrades} onInsert={insertPath} />
        <KeptTradesSwitches relaysInScope={relaysInScope} relays={runningRelays} />
      </Stack>
    );
  }

  return (
    <>
      <FormSectionTitle>Columns</FormSectionTitle>

      <div className={classes.codeAndFields}>
        <Stack gap="xs" miw={0}>
          <div>
            <Input.Label id={`${id}-label`} required labelElement="div">
              Code
            </Input.Label>
            <Input.Description id={`${id}-about`}>
              Write JavaScript that returns the cells of one row. Type <Code>$context.</Code> to see
              what your code can read. A date like <Code>$context.trade.timestamp</Code> becomes a
              date in the sheet, in UTC. Give its column a date format there, or it shows as a
              number.
            </Input.Description>
          </div>
          <Suspense
            fallback={
              <Center h={CODE_BOX_MIN_HEIGHT}>
                <Loader size="sm" aria-label="Loading the code editor" />
              </Center>
            }
          >
            <CodeEditor {...codeBoxProps} />
          </Suspense>
          <Input.Error id={`${id}-error`} style={{ overflowWrap: "anywhere" }}>
            {codeError}
          </Input.Error>
          <Text size="xs" c="dimmed" id={`${id}-size`}>
            {countBytes(sandboxCode).toLocaleString("en")} of {MAX_CODE_BYTES.toLocaleString("en")}{" "}
            bytes
          </Text>
          <UnknownFields fields={unknownFields} />
        </Stack>

        {isPhone ? (
          <Stack gap="xs" miw={0}>
            <Button
              variant="default"
              aria-expanded={showsFields}
              onClick={() => {
                setShowsFields(!showsFields);
              }}
            >
              {showsFields ? "Hide the trade's fields" : "Show the trade's fields"}
            </Button>
            <Collapse expanded={showsFields}>{fields}</Collapse>
          </Stack>
        ) : (
          <Stack miw={0}>{fields}</Stack>
        )}
      </div>

      <Stack gap="xs">
        <Group>
          <Button
            variant="default"
            leftSection={<IconPlayerPlay size={16} />}
            loading={preview.isPending}
            onClick={runPreview}
          >
            Run preview
          </Button>
          <Text size="sm" c="dimmed">
            Nothing is written to your sheet.
          </Text>
        </Group>
        {isPreviewErrorShown && (
          <Alert color="red" icon={<IconAlertTriangle />} role="alert">
            {errorMessageWithWait(previewError)}
          </Alert>
        )}
        {preview.data !== undefined && (
          <Stack gap="xs">
            {changedSincePreview !== null && (
              <Text size="sm" role="status" c="var(--mantine-color-yellow-text)">
                {changedSincePreview}
              </Text>
            )}
            <div style={{ opacity: changedSincePreview === null ? 1 : 0.55 }}>
              <PreviewResults response={preview.data} relays={runningRelays} />
            </div>
          </Stack>
        )}
      </Stack>
    </>
  );
}
