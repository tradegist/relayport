import { Divider, Text } from "@mantine/core";

/** The title over a group of fields of a form, with a line to its right. */
export function FormSectionTitle({ children }: { children: string }) {
  return (
    <Divider
      mt="xs"
      labelPosition="left"
      label={
        <Text span size="md" fw={700} c="var(--mantine-color-text)">
          {children}
        </Text>
      }
    />
  );
}
