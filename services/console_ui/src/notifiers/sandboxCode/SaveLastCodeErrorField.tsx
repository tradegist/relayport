import { Switch, Text } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";

import { SwitchWithText } from "../../components/form/SwitchWithText";

/** What the form of every notifier that runs the user's code holds of it. */
export interface SaveLastCodeErrorValues {
  /** Whether the last error of the code is saved, so that the user can read it. */
  saveLastCodeError: boolean;
}

interface SaveLastCodeErrorFieldProps<Values extends SaveLastCodeErrorValues> {
  form: UseFormReturnType<Values>;
}

/** Whether the last error of the code is saved for the user, and what it can hold. */
export function SaveLastCodeErrorField<Values extends SaveLastCodeErrorValues>({
  form,
}: SaveLastCodeErrorFieldProps<Values>) {
  return (
    <SwitchWithText
      control={
        <Switch
          label="Save the last error of the code"
          {...form.getInputProps("saveLastCodeError", { type: "checkbox" })}
        />
      }
    >
      <Text size="sm">
        {form.values.saveLastCodeError
          ? "If your code fails, RelayPort saves its last error, encrypted, so that you can see " +
            "here what went wrong and on which lines. The error can quote values from a trade, " +
            "even if trades themselves are not saved. It is deleted once a trade is written and " +
            "no trade that failed is still waiting."
          : "If your code fails, you only see that it failed, not why. An error that was already " +
            "saved is deleted when you save this form."}
      </Text>
    </SwitchWithText>
  );
}
