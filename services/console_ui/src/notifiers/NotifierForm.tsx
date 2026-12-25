import {
  Alert,
  Button,
  Checkbox,
  Divider,
  Group,
  Radio,
  Stack,
  Switch,
  Text,
  TextInput,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import { IconAlertTriangle, IconCircleCheck, IconCircleX, IconSend } from "@tabler/icons-react";
import { useEffect, useState } from "react";

import { errorMessage, isApiError } from "../api/client";
import type { TestRequest } from "../api/queries/notifiers";
import { useCreateNotifier, useTestNotifier, useUpdateNotifier } from "../api/queries/notifiers";
import type { Notifier, RelayId, RelaySummary } from "../api/types";
import { SecretField } from "../components/form/SecretField";
import {
  describeRelaysWithoutNotifier,
  relaysLeftWithoutNotifier,
  summariseRelaysWithoutNotifier,
} from "./relaysWithoutNotifier";
import type { NotifierFormValues } from "./form";
import {
  emptyFormValues,
  formValuesFromNotifier,
  isEmptyPatch,
  mapServerErrors,
  NAME_MAX_LENGTH,
  relaysOf,
  toCreatePayload,
  toPatchPayload,
  validateForm,
} from "./form";
import { relayLabelOfId } from "./format";

interface NotifierFormProps {
  /** The notifier being edited; null to add one. */
  notifier: Notifier | null;
  /** Every stored notifier, to tell what a change leaves undelivered. */
  allNotifiers: readonly Notifier[];
  /** Relays the instance runs; null while that is not known. */
  /** The relays this instance runs; null when they could not be loaded. */
  relays: readonly RelaySummary[] | null;
  debugOverrideActive: boolean;
  onSaved: () => void;
  onCancel: () => void;
  onDirtyChange: (dirty: boolean) => void;
  /** Edit only. */
  onDelete?: () => void;
}

export function NotifierForm({
  notifier,
  allNotifiers,
  relays,
  debugOverrideActive,
  onSaved,
  onCancel,
  onDirtyChange,
  onDelete,
}: NotifierFormProps) {
  const create = useCreateNotifier();
  const update = useUpdateNotifier();
  const test = useTestNotifier();
  // An error that belongs to no field. Shown at the top of the form.
  const [generalError, setGeneralError] = useState<string | null>(null);
  // The form values the shown test result was obtained with.
  const [testedValues, setTestedValues] = useState<string | null>(null);

  const form = useForm<NotifierFormValues>({
    mode: "controlled",
    initialValues: notifier === null ? emptyFormValues() : formValuesFromNotifier(notifier),
    validate: validateForm,
  });
  const values = form.values;

  const dirty = form.isDirty();
  useEffect(() => {
    onDirtyChange(dirty);
  }, [dirty, onDirtyChange]);

  // Relays to offer, by id: the ones this instance runs, plus any the notifier
  // is already scoped to (a relay taken out of RELAYS stays visible, so saving
  // does not silently drop it).
  const runningRelays = relays ?? [];
  const relayOptions: RelayId[] = [
    ...new Set([...runningRelays.map((relay) => relay.id), ...(notifier?.relays ?? [])]),
  ];

  // What saving these values would leave undelivered.
  const others = allNotifiers.filter((item) => item.id !== notifier?.id);
  const withoutNotifier = relaysLeftWithoutNotifier(runningRelays, allNotifiers, [
    ...others,
    { enabled: values.enabled, relays: relaysOf(values) },
  ]);

  const showServerError = (error: unknown) => {
    if (isApiError(error) && Object.keys(error.fields).length > 0) {
      const { errors, unmapped } = mapServerErrors(error.fields);
      form.setErrors(errors);
      setGeneralError(unmapped.length > 0 ? unmapped.join(" · ") : null);
      return;
    }
    if (isApiError(error) && error.status === 404 && notifier !== null) {
      setGeneralError("This notifier no longer exists. It may have been deleted in another tab.");
      return;
    }
    setGeneralError(errorMessage(error));
  };

  const handleSubmit = form.onSubmit((submitted) => {
    setGeneralError(null);
    const onError = showServerError;
    if (notifier === null) {
      create.mutate(toCreatePayload(submitted), {
        onSuccess: onSaved,
        onError,
      });
      return;
    }
    const patch = toPatchPayload(notifier, submitted);
    if (isEmptyPatch(patch)) {
      onSaved();
      return;
    }
    update.mutate({ id: notifier.id, patch }, { onSuccess: onSaved, onError });
  });

  const sendTest = () => {
    setGeneralError(null);
    if (form.validate().hasErrors) return;
    let request: TestRequest;
    if (notifier === null) {
      request = { kind: "unsaved", payload: toCreatePayload(values) };
    } else {
      const patch = toPatchPayload(notifier, values);
      request = {
        kind: "saved",
        id: notifier.id,
        patch: isEmptyPatch(patch) ? null : patch,
      };
    }
    const snapshot = JSON.stringify(values);
    test.mutate(request, {
      onSuccess: () => {
        setTestedValues(snapshot);
      },
      onError: showServerError,
    });
  };

  const saving = create.isPending || update.isPending;
  // A result is only shown for the values it was obtained with.
  const testResult =
    test.data !== undefined && testedValues === JSON.stringify(values) ? test.data : null;

  return (
    <form onSubmit={handleSubmit} noValidate>
      <Stack gap="md">
        {generalError !== null && (
          <Alert color="red" icon={<IconAlertTriangle />}>
            {generalError}
          </Alert>
        )}

        <Text size="sm" c="dimmed">
          Webhook — a signed HTTP POST for each batch of trades.
        </Text>

        <TextInput
          label="Name"
          placeholder="Production webhook"
          required
          maxLength={NAME_MAX_LENGTH}
          autoFocus={notifier === null}
          key={form.key("name")}
          {...form.getInputProps("name")}
        />

        <Switch
          label="Enabled"
          description="While off, trades are not sent to this notifier and are not queued for later."
          key={form.key("enabled")}
          {...form.getInputProps("enabled", { type: "checkbox" })}
        />

        <Radio.Group label="Applies to" key={form.key("scope")} {...form.getInputProps("scope")}>
          <Stack gap="xs" mt="xs">
            <Radio value="all" label="All relays, including relays added later" />
            <Radio value="selected" label="Only selected relays" />
          </Stack>
        </Radio.Group>

        {values.scope === "selected" && (
          <Checkbox.Group label="Relays" key={form.key("relays")} {...form.getInputProps("relays")}>
            {relayOptions.length === 0 ? (
              <Text size="sm" c="dimmed" mt="xs">
                {relays === null
                  ? "Could not load the relays. Close and reopen this form to retry."
                  : "This RelayPort instance runs no relays."}
              </Text>
            ) : (
              <Group mt="xs">
                {relayOptions.map((relayId) => (
                  <Checkbox
                    key={relayId}
                    value={relayId}
                    label={relayLabelOfId(relayId, runningRelays)}
                  />
                ))}
              </Group>
            )}
          </Checkbox.Group>
        )}

        {withoutNotifier !== null && (
          <Alert
            color="red"
            icon={<IconAlertTriangle />}
            title={summariseRelaysWithoutNotifier(withoutNotifier, "afterSaving")}
          >
            {describeRelaysWithoutNotifier(withoutNotifier, "afterSaving")}
          </Alert>
        )}

        <Divider label="Destination" labelPosition="left" />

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

        <Divider label="Custom header (optional)" labelPosition="left" />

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

        <Divider label="Test" labelPosition="left" />

        <Stack gap="xs">
          <Text size="sm" c="dimmed">
            Sends one signed request with no trades in it, using the values in this form. Nothing is
            saved.
            {debugOverrideActive &&
              " Debug mode is on, so the test goes to the debug inbox, not to this URL."}
          </Text>
          <Group>
            <Button
              variant="default"
              leftSection={<IconSend size={16} />}
              loading={test.isPending}
              disabled={saving}
              onClick={sendTest}
            >
              Send test
            </Button>
            {test.isPending && (
              <Text size="sm" c="dimmed" role="status">
                Waiting for the destination. This can take up to 30 seconds.
              </Text>
            )}
          </Group>
          {testResult !== null && (
            <Alert
              role="status"
              color={testResult.ok ? "green" : "red"}
              icon={testResult.ok ? <IconCircleCheck /> : <IconCircleX />}
              title={testResult.ok ? "Test delivered" : "Test failed"}
            >
              <Text size="sm" style={{ overflowWrap: "anywhere" }}>
                {testResult.detail} ({testResult.durationMs} ms)
              </Text>
            </Alert>
          )}
        </Stack>

        <Divider />

        <Group justify="space-between">
          {onDelete === undefined ? (
            <span />
          ) : (
            <Button variant="subtle" color="red" disabled={saving} onClick={onDelete}>
              Delete
            </Button>
          )}
          <Group>
            <Button variant="default" disabled={saving} onClick={onCancel}>
              Cancel
            </Button>
            <Button type="submit" loading={saving} disabled={test.isPending}>
              {notifier === null ? "Add notifier" : "Save changes"}
            </Button>
          </Group>
        </Group>
      </Stack>
    </form>
  );
}
