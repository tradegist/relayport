import { Alert, Code, List, Paper, Stack, Table, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

import type {
  RelaySummary,
  SandboxCodePreviewResponse,
  SandboxCodePreviewResult,
} from "../../api/types";
import { useIsPhone } from "../../components/useIsPhone";
import { describePreviewedTrade } from "../sandboxCode/seenTrades";

type Cell = NonNullable<SandboxCodePreviewResult["cells"]>[number];
type CodeError = NonNullable<SandboxCodePreviewResult["error"]>;

const WRAPPED = { overflowWrap: "anywhere", whiteSpace: "pre-wrap" } as const;

function describeError({ message, line }: CodeError): string {
  return line === null ? message : `Line ${line}: ${message}`;
}

/** As the sheet shows it, except an ISO date: the sheet shows a date, this the text the code returned. */
function describeCell(cell: Cell): string {
  if (cell === null) return "";
  return typeof cell === "boolean" ? String(cell).toUpperCase() : String(cell);
}

function summarise(results: readonly SandboxCodePreviewResult[]): string {
  const failedCount = results.filter((result) => result.error !== null).length;
  const rowCount = results.length - failedCount;
  const rows = `${rowCount} row${rowCount === 1 ? "" : "s"}`;
  if (failedCount === 0) return rows;
  return `${rows}. The code failed on ${failedCount} trade${failedCount === 1 ? "" : "s"}`;
}

interface PreviewResultsProps {
  response: SandboxCodePreviewResponse;
  relays: readonly RelaySummary[];
}

/** The rows the code gave: the user's own trades first, then the samples. */
export function PreviewResults({ response, relays }: PreviewResultsProps) {
  const isPhone = useIsPhone();
  if (response.error !== null) {
    return (
      <Alert color="red" icon={<IconAlertTriangle />} role="alert" title="The code did not run">
        <Text size="sm" style={WRAPPED}>
          {describeError(response.error)}
        </Text>
      </Alert>
    );
  }
  const isLatest = (result: SandboxCodePreviewResult) => result.trade.sampleName === null;
  const results = [
    ...response.results.filter(isLatest),
    ...response.results.filter((result) => !isLatest(result)),
  ];
  const columnCount = Math.max(1, ...results.map((result) => result.cells?.length ?? 0));
  const columns = Array.from({ length: columnCount }, (_, index) => index);
  const leftOut = response.leftOutTradeCount;

  return (
    <Stack gap="xs">
      <Text size="sm" role="status">
        {summarise(results)}
      </Text>
      {isPhone ? (
        results.map((result, index) => (
          <Paper key={index} withBorder p="xs">
            <Text size="sm" fw={600} style={WRAPPED}>
              {describePreviewedTrade(result, relays)}
            </Text>
            {result.error !== null ? (
              <Text size="sm" c="red" style={WRAPPED}>
                {describeError(result.error)}
              </Text>
            ) : (
              <List type="ordered" size="sm">
                {result.cells?.map((cell, cellIndex) => (
                  <List.Item key={cellIndex} style={WRAPPED}>
                    {describeCell(cell)}
                  </List.Item>
                ))}
              </List>
            )}
          </Paper>
        ))
      ) : (
        <Table.ScrollContainer minWidth={0} type="native">
          <Table withTableBorder withColumnBorders fz="sm" aria-label="Rows of the preview">
            <Table.Thead>
              <Table.Tr>
                <Table.Th scope="col">Trade</Table.Th>
                {columns.map((column) => (
                  <Table.Th key={column} scope="col">
                    {column + 1}
                  </Table.Th>
                ))}
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {results.map((result, index) => (
                <Table.Tr key={index}>
                  <Table.Th scope="row" fw={400} miw={150} style={WRAPPED}>
                    {describePreviewedTrade(result, relays)}
                  </Table.Th>
                  {result.error !== null ? (
                    <Table.Td colSpan={columnCount} c="red" style={WRAPPED}>
                      {describeError(result.error)}
                    </Table.Td>
                  ) : (
                    columns.map((column) => (
                      <Table.Td key={column} miw={80} maw={320} style={WRAPPED}>
                        {describeCell(result.cells?.[column] ?? null)}
                      </Table.Td>
                    ))
                  )}
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      {results.some((result) => result.trade.fillCount > 1) && (
        <Text size="xs" c="dimmed">
          When a trade has several fills, <Code>raw</Code> is from the first one, while price,
          volume, cost and fee cover them all.
        </Text>
      )}
      {leftOut > 0 && (
        <Text size="xs" c="dimmed">
          {leftOut === 1
            ? "1 of your latest trades was left out"
            : `${leftOut} of your latest trades were left out`}
          : a preview runs a limited number of trades.
        </Text>
      )}
    </Stack>
  );
}
