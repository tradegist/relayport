import type { WebhookNotifier } from "../../api/types";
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
      description="Webhook — a signed HTTP POST for each batch of trades."
      namePlaceholder="Production webhook"
      testDescription="Sends one signed request with no trades in it, using the values in this form. Nothing is saved."
      testDescriptionInDebugMode="Debug mode is on, so the test goes to the debug inbox, not to this URL."
      initialValues={notifier === null ? emptyWebhookValues() : webhookValuesFromNotifier(notifier)}
      validate={validateWebhookValues}
      toCreatePayload={toWebhookCreatePayload}
      toPatchPayload={(values) =>
        notifier === null ? { type: "webhook" } : toWebhookPatchPayload(notifier, values)
      }
      serverFields={WEBHOOK_SERVER_FIELDS}
      renderTypeFields={(form) => <WebhookFields form={form} notifier={notifier} />}
    />
  );
}
