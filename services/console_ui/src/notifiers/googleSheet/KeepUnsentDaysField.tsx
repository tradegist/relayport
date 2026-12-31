import { NumberInput, Stack, Switch, Text } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";

import type { GoogleSheetNotifier } from "../../api/types";
import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import { canBeKeepUnsentDays, findKeepUnsentDays, MAX_KEEP_UNSENT_DAYS } from "./googleSheetValues";
import classes from "./KeepUnsentDaysField.module.css";
import { describeFewerDays, describeKeepUnsentDays } from "./waitingTrades";

interface KeepUnsentDaysFieldProps {
  form: UseFormReturnType<GoogleSheetFormValues>;
  /** The notifier being edited; null to add one. */
  notifier: GoogleSheetNotifier | null;
}

/**
 * Whether a trade that could not be written is kept, for how long, and what
 * that does not cover. Off is what the API holds as 0 days.
 */
export function KeepUnsentDaysField({ form, notifier }: KeepUnsentDaysFieldProps) {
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
      <div className={classes.switchAndDays}>
        <Switch
          label="Save the trade and try again"
          // An error of the days has no field to show on while they are hidden.
          error={keepsUnsentTrades ? undefined : form.errors.keepUnsentDays}
          {...form.getInputProps("keepsUnsentTrades", { type: "checkbox" })}
        />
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
          {days !== null && <Text size="sm">{describeKeepUnsentDays(days)}</Text>}
          <Text size="sm" c="dimmed">
            This does not cover two other things: the latest trade of each relay and source, kept
            for the preview (you can turn that off above), and a log of all fills, kept for 30 days.
            The administrator of this RelayPort can read that log. It holds what RelayPort knows of
            each fill and trade, such as the symbol, side, volume, price, cost, fee, time, and order
            and execution numbers, but not the raw data of your broker.
          </Text>
        </Stack>
      </div>
    </>
  );
}
