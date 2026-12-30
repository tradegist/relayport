import {
  Alert,
  Button,
  Code,
  Group,
  Select,
  Stack,
  Text,
  TextInput,
  VisuallyHidden,
} from "@mantine/core";
import { IconPlus } from "@tabler/icons-react";
import { memo, useId, useState } from "react";

import type { ContextValue } from "../../components/codeEditor/contextPaths";
import {
  listContextValues,
  toPathCode,
  toStepCode,
} from "../../components/codeEditor/contextPaths";
import { describeValue, shortenText } from "../../components/codeEditor/untrustedText";
import type { SeenTrade } from "./seenTrades";
import classes from "./TradeFields.module.css";

interface FieldGroup {
  title: string;
  fields: ContextValue[];
}

function groupFields(trade: SeenTrade): FieldGroup[] {
  const values = listContextValues(trade.context);
  const isRaw = ({ path }: ContextValue) => path[0] === "trade" && path[1] === "raw";
  return [
    {
      title: "The trade",
      fields: values.filter((field) => field.path[0] === "trade" && !isRaw(field)),
    },
    { title: "The relay", fields: values.filter((field) => field.path[0] === "relay") },
    { title: `raw: what the broker sent, ${trade.label}`, fields: values.filter(isRaw) },
  ];
}

/** `option.strike`: the path as it reads inside its group. */
function shortName({ path }: ContextValue): string {
  const code = path
    .slice(1)
    .map((step) => toStepCode(step, false))
    .join("");
  return shortenText(code.replace(/^\./, ""), 120);
}

interface TradeFieldsProps {
  /** Never empty: the samples are always there. */
  trades: readonly SeenTrade[];
  onInsert: (pathCode: string) => void;
}

/**
 * Every field the code can read, with its value in one trade, and a button to
 * use it. Not rendered again on every key typed in the code: it can be long.
 */
export const TradeFields = memo(function TradeFields({ trades, onInsert }: TradeFieldsProps) {
  const listId = useId();
  const [chosenKey, setChosenKey] = useState<string | null>(null);
  const [filter, setFilter] = useState("");
  const [insertedCode, setInsertedCode] = useState<string | null>(null);

  // The chosen one can go: its relay is out of the scope, or keeps no trades any more.
  const trade = trades.find((item) => item.key === chosenKey) ?? trades[0];
  if (trade === undefined) return null;

  const toOptions = (items: readonly SeenTrade[]) =>
    items.map((item) => ({ value: item.key, label: item.name }));
  const samples = trades.filter((item) => item.isSample);
  const latest = trades.filter((item) => !item.isSample);
  const { fillCount } = trade.context.trade;

  const wanted = filter.trim().toLowerCase();
  const groups = groupFields(trade)
    .map((group) => ({
      ...group,
      fields: group.fields.filter((field) => shortName(field).toLowerCase().includes(wanted)),
    }))
    .filter((group) => group.fields.length > 0);

  return (
    <Stack gap="xs">
      <Select
        label="Fields of"
        data={[
          ...(latest.length === 0
            ? []
            : [{ group: "Your latest trades", items: toOptions(latest) }]),
          { group: "Samples (invented trades)", items: toOptions(samples) },
        ]}
        value={trade.key}
        onChange={setChosenKey}
        allowDeselect={false}
      />
      {fillCount > 1 && (
        <Alert color="yellow" p="xs" role="note">
          This trade has {fillCount} fills. <Code>raw</Code> is from the first one, while price,
          volume, cost and fee cover them all.
        </Alert>
      )}
      <TextInput
        aria-label="Find a field"
        placeholder="Find a field"
        value={filter}
        onChange={(event) => {
          setFilter(event.currentTarget.value);
        }}
        aria-controls={listId}
      />
      <div id={listId} className={classes.list} role="group" aria-label="Fields">
        {groups.length === 0 && (
          <Text size="sm" c="dimmed" p="xs">
            No field has this in its name.
          </Text>
        )}
        {groups.map((group) => (
          <section key={group.title} aria-label={group.title}>
            <Text size="xs" fw={600} c="dimmed" className={classes.groupTitle}>
              {group.title}
            </Text>
            {group.fields.map((field) => {
              const pathCode = toPathCode(field.path);
              return (
                <Group key={pathCode} className={classes.field} wrap="nowrap" gap="xs">
                  <div className={classes.nameAndValue}>
                    <span className={classes.name}>{shortName(field)}</span>
                    <span className={classes.value}>{describeValue(field.value)}</span>
                  </div>
                  <Button
                    size="compact-xs"
                    variant="default"
                    leftSection={<IconPlus size={12} aria-hidden />}
                    aria-label={`Insert ${pathCode}`}
                    onClick={() => {
                      onInsert(pathCode);
                      setInsertedCode(pathCode);
                    }}
                  >
                    Insert
                  </Button>
                </Group>
              );
            })}
          </section>
        ))}
      </div>
      <VisuallyHidden role="status">
        {insertedCode !== null && `${insertedCode} was inserted in your code`}
      </VisuallyHidden>
    </Stack>
  );
});
