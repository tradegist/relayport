import { Alert, Button, Center, Code, Collapse, Group, Loader, Stack, Text } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";
import { IconAlertTriangle, IconPlayerPlay } from "@tabler/icons-react";
import type { RefObject } from "react";
import { useCallback, useMemo, useState } from "react";

import { errorMessage, errorMessageWithWait, isApiError } from "../../api/client";
import { usePreview, usePreviewTrades } from "../../api/queries/sandboxCode";
import type {
  NotifierCodeError,
  PreviewTradesResponse,
  RelayId,
  RelaySummary,
  SandboxCodePreviewRequest,
} from "../../api/types";
import type { CodeBoxHandle, FailedLine } from "../../components/codeEditor/codeBox";
import { CodeField } from "../../components/codeEditor/CodeField";
import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import { useIsPhone } from "../../components/useIsPhone";
import { relaysOf } from "../form";
import classes from "./ColumnsFields.module.css";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import { findCodeProblem } from "./googleSheetValues";
import { findLineOfLastError, listFailedLinesOfPreview } from "../sandboxCode/failedLines";
import { KeptTradesSwitches } from "../sandboxCode/KeptTradesSwitches";
import { PreviewResults } from "./PreviewResults";
import type { SeenTrade } from "../sandboxCode/seenTrades";
import { findRelaysInScope, listSeenTrades } from "../sandboxCode/seenTrades";
import { TradeFields } from "../sandboxCode/TradeFields";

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
  /** The last error of the saved code for a real trade. */
  lastCodeError: NotifierCodeError | null;
  codeBoxRef: RefObject<CodeBoxHandle | null>;
}

/** The code that makes the cells of a row, what it can read, and a try without the sheet. */
export function ColumnsFields({ form, relays, lastCodeError, codeBoxRef }: ColumnsFieldsProps) {
  const isPhone = useIsPhone();
  const [showsFields, setShowsFields] = useState(false);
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

  const insertPath = useCallback(
    (pathCode: string) => {
      codeBoxRef.current?.insertPath(pathCode);
    },
    [codeBoxRef],
  );

  const failedLines = useMemo(() => {
    const lines: FailedLine[] = [];
    const line = lastCodeError === null ? null : findLineOfLastError(lastCodeError, sandboxCode);
    if (line !== null) lines.push({ line, note: "the last error of the code came from here." });
    // Of a preview of this very code only.
    if (preview.data !== undefined && previewed?.sandboxCode === sandboxCode) {
      for (const failed of listFailedLinesOfPreview(preview.data)) {
        lines.push({ line: failed, note: "the preview failed here." });
      }
    }
    return lines;
  }, [lastCodeError, sandboxCode, preview.data, previewed]);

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
          <CodeField
            ref={codeBoxRef}
            value={sandboxCode}
            onChange={(code) => {
              form.setFieldValue("sandboxCode", code);
            }}
            description={
              <>
                Write JavaScript that returns the cells of one row. Type <Code>$context.</Code> to
                see what your code can read. A date like <Code>$context.trade.timestamp</Code>{" "}
                becomes a date in the sheet, in UTC. Give its column a date format there, or it
                shows as a number.
              </>
            }
            error={form.errors.sandboxCode}
            seenContexts={seenTrades}
            failedLines={failedLines}
          />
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

      {(isPreviewErrorShown || preview.data !== undefined) && (
        <Stack gap="xs">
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
      )}
    </>
  );
}
