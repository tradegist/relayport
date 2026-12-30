import { NumberInput, Stack, Text } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";

import type { GoogleSheetNotifier } from "../../api/types";
import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import { MAX_KEEP_UNSENT_DAYS, readKeepUnsentDays } from "./googleSheetValues";
import { describeFewerDays, describeKeepUnsentDays } from "./waitingTrades";

interface KeepUnsentDaysFieldProps {
  form: UseFormReturnType<GoogleSheetFormValues>;
  /** The notifier being edited; null to add one. */
  notifier: GoogleSheetNotifier | null;
}

/** How long a trade that could not be written is kept, and what that does not cover. */
export function KeepUnsentDaysField({ form, notifier }: KeepUnsentDaysFieldProps) {
  const days = readKeepUnsentDays(form.values.keepUnsentDays);
  const fewerDays =
    notifier === null || days === null
      ? null
      : describeFewerDays(days, notifier.settings.keepUnsentDays, notifier.waitingTradeCount);
  return (
    <>
      <FormSectionTitle>Retention</FormSectionTitle>
      <Stack gap="xs">
        <NumberInput
          label="Keep unsent trades for"
          suffix={days === 1 ? " day" : " days"}
          min={0}
          max={MAX_KEEP_UNSENT_DAYS}
          clampBehavior="none"
          allowDecimal={false}
          allowNegative={false}
          required
          maw={220}
          {...form.getInputProps("keepUnsentDays")}
        />
        {fewerDays !== null && (
          <Text size="sm" fw={600} role="status" c="var(--mantine-color-yellow-text)">
            {fewerDays}
          </Text>
        )}
        {days !== null && <Text size="sm">{describeKeepUnsentDays(days)}</Text>}
        <Text size="sm" c="dimmed">
          This does not cover two other things: the latest trade of each relay and source, kept for
          the preview (you can turn that off above), and a log of all fills, kept for 30 days, which
          the administrator of this RelayPort can read.
        </Text>
      </Stack>
    </>
  );
}
