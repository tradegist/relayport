import { TextInput } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";

import type { WebhookNotifier } from "../../api/types";
import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import { SecretField } from "../../components/form/SecretField";
import type { WebhookFormValues } from "./webhookValues";

interface WebhookFieldsProps {
  form: UseFormReturnType<WebhookFormValues>;
  /** The webhook being edited; null to add one. */
  notifier: WebhookNotifier | null;
}

/** Where a webhook sends, and what signs its requests. */
export function WebhookFields({ form, notifier }: WebhookFieldsProps) {
  const values = form.values;
  return (
    <>
      <FormSectionTitle>Destination</FormSectionTitle>

      <TextInput
        label="URL"
        type="url"
        inputMode="url"
        placeholder="https://example.com/webhook"
        required
        autoComplete="off"
        key={form.key("url")}
        {...form.getInputProps("url")}
      />

      <SecretField
        label="Signing secret"
        description="Signs every request (HMAC-SHA256, in the X-Signature-256 header). The receiver needs the same value."
        required
        status={notifier?.secrets.secret ?? null}
        mode={values.secretMode}
        value={values.secret}
        error={form.errors.secret}
        onModeChange={(mode) => {
          form.setFieldValue("secretMode", mode);
        }}
        onValueChange={(value) => {
          form.setFieldValue("secret", value);
        }}
      />

      <FormSectionTitle>Custom header (optional)</FormSectionTitle>

      <TextInput
        label="Header name"
        description="An extra header sent with every request, e.g. for the receiver's own authentication."
        placeholder="Authorization"
        autoComplete="off"
        key={form.key("headerName")}
        {...form.getInputProps("headerName")}
      />

      <SecretField
        label="Header value"
        clearable
        disabled={values.headerName.trim() === ""}
        status={notifier?.secrets.headerValue ?? null}
        mode={values.headerValueMode}
        value={values.headerValue}
        error={form.errors.headerValue}
        onModeChange={(mode) => {
          form.setFieldValue("headerValueMode", mode);
        }}
        onValueChange={(value) => {
          form.setFieldValue("headerValue", value);
        }}
      />
    </>
  );
}
