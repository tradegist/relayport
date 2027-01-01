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
import type { UseFormReturnType } from "@mantine/form";
import { useForm } from "@mantine/form";
import { IconAlertTriangle, IconCircleCheck, IconCircleX, IconSend } from "@tabler/icons-react";
import type { FocusEventHandler, ReactNode } from "react";
import { useEffect, useRef, useState } from "react";

import { errorMessage, isApiError } from "../api/client";
import type { TestRequest } from "../api/queries/notifiers";
import { useCreateNotifier, useTestNotifier, useUpdateNotifier } from "../api/queries/notifiers";
import type { Notifier, NotifierCreate, NotifierPatch, RelayId, RelaySummary } from "../api/types";
import {
  describeRelaysWithoutNotifier,
  relaysLeftWithoutNotifier,
  summariseRelaysWithoutNotifier,
} from "./relaysWithoutNotifier";
import type { FormErrors, ServerFields, SharedFormValues } from "./form";
import { isEmptyPatch, isNameInUse, mapServerErrors, NAME_MAX_LENGTH, relaysOf } from "./form";
import { relayLabelOfId, typeLabel } from "./format";

/** What the form needs whatever the notifier's type. */
export interface NotifierFormProps {
  /** The notifier being edited; null to add one. */
  notifier: Notifier | null;
  /** Every stored notifier, to tell what a change leaves undelivered. */
  allNotifiers: readonly Notifier[];
  /** Relays the instance runs; null while that is not known. */
  relays: readonly RelaySummary[] | null;
  debugOverrideActive: boolean;
  onSaved: () => void;
  onCancel: () => void;
  onDirtyChange: (dirty: boolean) => void;
  /** Edit only. */
  onDelete?: () => void;
}

interface TestTexts {
  button: string;
  /** While the answer is awaited. */
  waiting: string;
  succeeded: string;
  failed: string;
}

/** The parts of the test delivery. The form of each type decides where they go. */
export interface TestDeliveryParts {
  /** What a test does. */
  description: ReactNode;
  /** The button, and what is awaited after a click. */
  button: ReactNode;
  /** Null until there is one for the values in the form. */
  result: ReactNode;
}

/** What one type of notifier brings to the form. */
interface TypeOfNotifierProps<Values extends SharedFormValues> {
  type: Notifier["type"];
  /** One line at the top that says what the notifier does. */
  description: string;
  namePlaceholder: string;
  /** What a test delivery does. */
  testDescription: string;
  /** Added to it while the debug inbox receives every delivery. */
  testDescriptionInDebugMode: string;
  testTexts: TestTexts;
  /**
   * The values a test uses, with the others replaced by ones that are always
   * valid: only a mistake in what it uses stops a test, and only a change of
   * that hides its result. By default it uses all of them.
   */
  toTestedValues?: (values: Values) => Values;
  /** What happens to trades while the notifier is off. */
  enabledDescription: string;
  /** Under the "Enabled" switch: that something else than the user turned it off, or will. */
  renderPauseNote?: (form: UseFormReturnType<Values>) => ReactNode;
  /** The stored values when editing, empty ones to add a notifier. */
  initialValues: Values;
  validate: (values: Values) => FormErrors<Values>;
  toCreatePayload: (values: Values) => NotifierCreate;
  /** The changes against the stored notifier. Called only when editing. */
  toPatchPayload: (values: Values) => NotifierPatch;
  serverFields: ServerFields<Values>;
  /** An error that belongs to no field, in words. By default the message of the API. */
  describeError?: (error: unknown) => string;
  /** Called with every error of the API, after it is shown. */
  onServerError?: (error: unknown) => void;
  /** For a long form: go to the first error, which can be out of sight. */
  goesToFirstError?: boolean;
  /** The fields only this type has, and the test delivery. */
  renderTypeFields: (form: UseFormReturnType<Values>, test: TestDeliveryParts) => ReactNode;
}

/**
 * The form of a notifier: its name, whether it is on, its relays, the test
 * delivery, and saving or deleting it. Rendered by the form of each type
 * (`webhook/WebhookForm`), which brings its own fields.
 */
export function NotifierForm<Values extends SharedFormValues>({
  notifier,
  allNotifiers,
  relays,
  debugOverrideActive,
  onSaved,
  onCancel,
  onDirtyChange,
  onDelete,
  type,
  description,
  namePlaceholder,
  testDescription,
  testDescriptionInDebugMode,
  testTexts,
  toTestedValues = (values) => values,
  enabledDescription,
  renderPauseNote,
  describeError = errorMessage,
  onServerError,
  goesToFirstError = false,
  initialValues,
  validate,
  toCreatePayload,
  toPatchPayload,
  serverFields,
  renderTypeFields,
}: NotifierFormProps & TypeOfNotifierProps<Values>) {
  const create = useCreateNotifier();
  const update = useUpdateNotifier();
  const test = useTestNotifier();
  // An error that belongs to no field. Shown at the top of the form.
  const [generalError, setGeneralError] = useState<string | null>(null);
  // What `toTestedValues` gave for the shown test result.
  const [testedValues, setTestedValues] = useState<string | null>(null);

  const others = allNotifiers.filter((item) => item.id !== notifier?.id);
  // A name the notifier already has stays valid, also when another one shares
  // it: only a new name must be free, as for the API.
  const isNameTaken = (name: string) =>
    name.trim() !== notifier?.name && isNameInUse(name, type, others);

  const form = useForm<Values>({
    mode: "controlled",
    initialValues,
    validate: (toValidate) => {
      const errors = validate(toValidate);
      if (errors.name !== undefined || !isNameTaken(toValidate.name)) return errors;
      return { ...errors, name: `Another ${typeLabel(type)} notifier has this name` };
    },
  });
  const values = form.values;

  const dirty = form.isDirty();
  useEffect(() => {
    onDirtyChange(dirty);
    // A form that is gone reports no changes. Nor does one hidden behind the
    // sign-in, until it is shown again.
    return () => {
      onDirtyChange(false);
    };
  }, [dirty, onDirtyChange]);

  // Relays to offer, by id: the ones this instance runs, plus any the notifier
  // is already scoped to (a relay taken out of RELAYS stays visible, so saving
  // does not silently drop it).
  const runningRelays = relays ?? [];
  const relayOptions: RelayId[] = [
    ...new Set([...runningRelays.map((relay) => relay.id), ...(notifier?.relays ?? [])]),
  ];

  // What saving these values would leave undelivered.
  const withoutNotifier = relaysLeftWithoutNotifier(runningRelays, allNotifiers, [
    ...others,
    { enabled: values.enabled, relays: relaysOf(values) },
  ]);

  const formRef = useRef<HTMLFormElement>(null);
  /** How often errors were shown: each time, the first one is brought into view. */
  const [errorRound, setErrorRound] = useState(0);
  const goToFirstError = () => {
    setErrorRound((round) => round + 1);
  };
  useEffect(() => {
    if (!goesToFirstError || errorRound === 0) return;
    const element = formRef.current?.querySelector<HTMLElement>(
      "[aria-invalid=true], [data-form-error]",
    );
    element?.scrollIntoView({ block: "center" });
    element?.focus({ preventScroll: true });
  }, [goesToFirstError, errorRound]);

  const showServerError = (error: unknown) => {
    // The session is over: the sign-in takes the place of the form.
    if (isApiError(error) && error.status === 401) return;
    onServerError?.(error);
    goToFirstError();
    if (isApiError(error) && Object.keys(error.fields).length > 0) {
      const { errors, unmapped } = mapServerErrors(error.fields, serverFields);
      form.setErrors(errors);
      setGeneralError(unmapped.length > 0 ? unmapped.join(" · ") : null);
      return;
    }
    if (isApiError(error) && error.status === 404 && notifier !== null) {
      setGeneralError("This notifier no longer exists. It may have been deleted in another tab.");
      return;
    }
    setGeneralError(describeError(error));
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
    const patch = toPatchPayload(submitted);
    if (isEmptyPatch(patch)) {
      onSaved();
      return;
    }
    update.mutate({ id: notifier.id, patch }, { onSuccess: onSaved, onError });
  }, goToFirstError);

  const sendTest = () => {
    setGeneralError(null);
    const tested = toTestedValues(values);
    const errors = validate(tested);
    form.setErrors(errors);
    if (Object.keys(errors).length > 0) {
      goToFirstError();
      return;
    }
    let request: TestRequest;
    if (notifier === null) {
      request = { kind: "unsaved", payload: toCreatePayload(tested) };
    } else {
      const patch = toPatchPayload(tested);
      request = {
        kind: "saved",
        id: notifier.id,
        patch: isEmptyPatch(patch) ? null : patch,
      };
    }
    const snapshot = JSON.stringify(tested);
    test.mutate(request, {
      onSuccess: () => {
        setTestedValues(snapshot);
      },
      onError: showServerError,
    });
  };

  const saving = create.isPending || update.isPending;
  const nameProps = form.getInputProps("name");
  // Given a type here: the form hands out its handlers untyped.
  const tellFormNameWasLeft = nameProps.onBlur as FocusEventHandler<HTMLInputElement> | undefined;
  // A result is only shown for the values it was obtained with.
  const testResult =
    test.data !== undefined && testedValues === JSON.stringify(toTestedValues(values))
      ? test.data
      : null;

  const testParts: TestDeliveryParts = {
    description: (
      <Text size="sm" c="dimmed">
        {testDescription}
        {debugOverrideActive && ` ${testDescriptionInDebugMode}`}
      </Text>
    ),
    button: (
      <Group>
        <Button
          variant="default"
          leftSection={<IconSend size={16} />}
          loading={test.isPending}
          disabled={saving}
          onClick={sendTest}
        >
          {testTexts.button}
        </Button>
        {test.isPending && (
          <Text size="sm" c="dimmed" role="status">
            {testTexts.waiting}
          </Text>
        )}
      </Group>
    ),
    result: testResult !== null && (
      <Alert
        role="status"
        color={testResult.ok ? "green" : "red"}
        icon={testResult.ok ? <IconCircleCheck /> : <IconCircleX />}
        title={testResult.ok ? testTexts.succeeded : testTexts.failed}
      >
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {testResult.detail} ({testResult.durationMs} ms)
        </Text>
      </Alert>
    ),
  };

  return (
    <form ref={formRef} onSubmit={handleSubmit} noValidate>
      <Stack gap="md">
        {generalError !== null && (
          <Alert color="red" icon={<IconAlertTriangle />} data-form-error tabIndex={-1}>
            {generalError}
          </Alert>
        )}

        <Text size="sm" c="dimmed">
          {description}
        </Text>

        <TextInput
          label="Name"
          placeholder={namePlaceholder}
          required
          maxLength={NAME_MAX_LENGTH}
          autoFocus={notifier === null}
          key={form.key("name")}
          {...nameProps}
          onBlur={(event) => {
            tellFormNameWasLeft?.(event);
            // A name is checked as soon as it is left, so that one in use is
            // known before the rest is filled in. An empty one waits for the
            // save: nothing was typed yet.
            if (values.name.trim() !== "") form.validateField("name");
          }}
        />

        <Switch
          label="Enabled"
          description={enabledDescription}
          key={form.key("enabled")}
          {...form.getInputProps("enabled", { type: "checkbox" })}
        />

        {renderPauseNote?.(form)}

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

        {renderTypeFields(form, testParts)}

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
