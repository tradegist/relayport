import { Button, Group, Input, PasswordInput, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";

import type { SecretStatus } from "../../api/types";

/**
 * What a form does with a stored secret on save: leave it as it is, replace
 * it with the typed value, or remove it. `keep` is only possible when a value
 * is already stored.
 */
export type SecretMode = "keep" | "replace" | "clear";

interface SecretFieldProps {
  label: string;
  description?: ReactNode;
  /** What is stored for this secret; null when nothing is saved yet. */
  status: SecretStatus | null;
  mode: SecretMode;
  value: string;
  onModeChange: (mode: SecretMode) => void;
  onValueChange: (value: string) => void;
  /** An optional secret can be removed; a required one only replaced. */
  clearable?: boolean;
  required?: boolean;
  disabled?: boolean;
  error?: ReactNode;
}

function storedSummary(status: SecretStatus): string {
  return status.hint === null ? "Set" : `Set · ends in ${status.hint}`;
}

/**
 * A write-only secret.
 *
 * The API never returns a stored secret, so there is nothing to put in the
 * input. A stored secret is shown as "Set" with explicit Replace / Remove
 * actions — never as a pre-filled, masked input, because a blank input could
 * then mean either "keep it" or "erase it".
 */
export function SecretField({
  label,
  description,
  status,
  mode,
  value,
  onModeChange,
  onValueChange,
  clearable = false,
  required = false,
  disabled = false,
  error,
}: SecretFieldProps) {
  const stored = status?.isSet === true;

  if (!stored || mode === "replace") {
    return (
      <Stack gap={4}>
        <PasswordInput
          label={label}
          description={description}
          required={required}
          disabled={disabled}
          error={error}
          value={value}
          // Not a login: keep the browser and password managers from
          // offering to fill the console password in here.
          autoComplete="off"
          data-1p-ignore
          data-lpignore="true"
          onChange={(event) => {
            onValueChange(event.currentTarget.value);
          }}
        />
        {stored && (
          <Group>
            <Button
              variant="subtle"
              size="compact-xs"
              onClick={() => {
                onValueChange("");
                onModeChange("keep");
              }}
            >
              Keep the current {label.toLowerCase()}
            </Button>
          </Group>
        )}
      </Stack>
    );
  }

  return (
    <Input.Wrapper label={label} description={description} error={error} required={required}>
      <Group gap="xs" mt={4}>
        {mode === "keep" ? (
          <>
            <Text size="sm">{storedSummary(status)}</Text>
            <Button
              variant="default"
              size="compact-xs"
              disabled={disabled}
              aria-label={`Replace ${label.toLowerCase()}`}
              onClick={() => {
                onModeChange("replace");
              }}
            >
              Replace
            </Button>
            {clearable && (
              <Button
                variant="subtle"
                color="red"
                size="compact-xs"
                disabled={disabled}
                aria-label={`Remove ${label.toLowerCase()}`}
                onClick={() => {
                  onModeChange("clear");
                }}
              >
                Remove
              </Button>
            )}
          </>
        ) : (
          <>
            <Text size="sm">Will be removed when you save</Text>
            <Button
              variant="subtle"
              size="compact-xs"
              onClick={() => {
                onModeChange("keep");
              }}
            >
              Undo
            </Button>
          </>
        )}
      </Group>
    </Input.Wrapper>
  );
}
