import { Stack } from "@mantine/core";

import type { WebhookNotifier } from "../../api/types";
import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import type { NotifierFormProps } from "../NotifierForm";
import { NotifierForm } from "../NotifierForm";
import { WebhookFields } from "./WebhookFields";
import {
  emptyWebhookValues,
  toWebhookCreatePayload,
  toWebhookPatchPayload,
  validateWebhookValues,
  WEBHOOK_SERVER_FIELDS,
  webhookValuesFromNotifier,
} from "./webhookValues";

interface WebhookFormProps extends NotifierFormProps {
  notifier: WebhookNotifier | null;
}

/** Add or edit a webhook. */
export function WebhookForm(props: WebhookFormProps) {
  const { notifier } = props;
  return (
    <NotifierForm
      {...props}
      type="webhook"
      description="Webhook — a signed HTTP POST for each batch of trades."
      namePlaceholder="Production webhook"
      testDescription="Sends one signed request with no trades in it, using the values in this form. Nothing is saved."
      testDescriptionInDebugMode="Debug mode is on, so the test goes to the debug inbox, not to this URL."
      testTexts={{
        button: "Send test",
        waiting: "Waiting for the destination. This can take up to 30 seconds.",
        succeeded: "Test delivered",
        failed: "Test failed",
      }}
      enabledDescription="While off, trades are not sent to this notifier and are not queued for later."
      initialValues={notifier === null ? emptyWebhookValues() : webhookValuesFromNotifier(notifier)}
      validate={validateWebhookValues}
      toCreatePayload={toWebhookCreatePayload}
      toPatchPayload={(values) =>
        notifier === null ? { type: "webhook" } : toWebhookPatchPayload(notifier, values)
      }
      serverFields={WEBHOOK_SERVER_FIELDS}
      renderTypeFields={(form, test) => (
        <>
          <WebhookFields form={form} notifier={notifier} />
          <FormSectionTitle>Test</FormSectionTitle>
          <Stack gap="xs">
            {test.description}
            {test.button}
            {test.result}
          </Stack>
        </>
      )}
    />
  );
}
