import { NumberInput, Stack, Switch, Text } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";

import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import { SwitchWithText } from "../../components/form/SwitchWithText";
import type { KeepUnsentDaysValues } from "./keepUnsentDays";
import {
  canBeKeepUnsentDays,
  describeFewerDays,
  findKeepUnsentDays,
  MAX_KEEP_UNSENT_DAYS,
} from "./keepUnsentDays";
import type { QueuedNotifier, QueuedNotifierTexts } from "./queuedNotifier";

interface KeepUnsentDaysFieldProps<Values extends KeepUnsentDaysValues> {
  form: UseFormReturnType<Values>;
  /** The notifier being edited; null to add one. */
  notifier: QueuedNotifier | null;
  texts: QueuedNotifierTexts;
}

/**
 * Whether a trade that could not be written is kept, for how long, and what
 * that does not cover. Off is what the API holds as 0 days.
 */
export function KeepUnsentDaysField<Values extends KeepUnsentDaysValues>({
  form,
  notifier,
  texts,
}: KeepUnsentDaysFieldProps<Values>) {
  const { keepsUnsentTrades, keepUnsentDays } = form.values;
  const days = findKeepUnsentDays(form.values);
  const typedDays = Number(keepUnsentDays);
  const fewerDays =
    notifier === null || days === null
      ? null
      : describeFewerDays(days, notifier.settings.keepUnsentDays, notifier.waitingTradeCount);
  return (
    <>
      <FormSectionTitle>{"If a trade can't be written"}</FormSectionTitle>
      <SwitchWithText
        control={
          <Switch
            label="Save the trade and try again"
            // An error of the days has no field to show on while they are hidden.
            error={keepsUnsentTrades ? undefined : form.errors.keepUnsentDays}
            {...form.getInputProps("keepsUnsentTrades", { type: "checkbox" })}
          />
        }
      >
        <Stack gap="xs" miw={0}>
          {keepsUnsentTrades && (
            <NumberInput
              label="Keep unsent trades for"
              suffix={typedDays === 1 ? " day" : " days"}
              min={1}
              max={MAX_KEEP_UNSENT_DAYS}
              clampBehavior="none"
              // A key that would make the days 0, more than the most, or start
              // them with a 0 does nothing. An empty field is allowed while typing.
              isAllowed={({ value, floatValue }) =>
                floatValue === undefined ||
                (!value.startsWith("0") && canBeKeepUnsentDays(floatValue))
              }
              allowDecimal={false}
              allowNegative={false}
              required
              maw={220}
              {...form.getInputProps("keepUnsentDays")}
            />
          )}
          {fewerDays !== null && (
            <Text size="sm" fw={600} role="status" c="var(--mantine-color-yellow-text)">
              {fewerDays}
            </Text>
          )}
          {days !== null && (
            <Text size="sm">{days === 0 ? texts.tradesNotKept : texts.tradesKept}</Text>
          )}
          <Text size="sm" c="dimmed">
            {texts.whatIsNotCovered}
          </Text>
        </Stack>
      </SwitchWithText>
    </>
  );
}
