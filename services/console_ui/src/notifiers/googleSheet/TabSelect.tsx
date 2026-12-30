import { Alert, Button, Group, Loader, Select, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";

import { errorMessageWithWait, isApiError } from "../../api/client";
import type { useGoogleSheetTabs } from "../../api/queries/googleAccounts";
import type { GoogleTab } from "../../api/types";

function describeTab(tab: GoogleTab): string {
  if (tab.isProtected) return `${tab.title} (protected, you cannot edit it)`;
  return tab.isHidden ? `${tab.title} (hidden)` : tab.title;
}

/** Why the saved tab cannot be used any more. Null when it can. */
function describeLostTab(
  tabs: readonly GoogleTab[],
  tabId: number | null,
  tabName: string,
): string | null {
  if (tabId === null) return null;
  const tab = tabs.find((item) => item.id === tabId);
  if (tab === undefined) return `The tab "${tabName}" is gone. Choose another one.`;
  return tab.isProtected ? `You cannot edit the tab "${tab.title}". Choose another one.` : null;
}

interface TabSelectProps {
  tabs: ReturnType<typeof useGoogleSheetTabs>;
  tabId: number | null;
  /** The name the chosen tab had when it was chosen. */
  tabName: string;
  error: ReactNode;
  onChange: (tab: GoogleTab) => void;
}

/** The tab of the chosen file the rows go to. */
export function TabSelect({ tabs, tabId, tabName, error, onChange }: TabSelectProps) {
  const reload = () => void tabs.refetch();
  if (tabs.data === undefined) {
    if (!tabs.isError || tabs.isFetching) {
      return (
        <Group gap="xs" role="status">
          <Loader size="xs" aria-hidden />
          <Text size="sm">Loading the tabs…</Text>
        </Group>
      );
    }
    // Behind the sign-in.
    if (isApiError(tabs.error) && tabs.error.status === 401) return null;
    return (
      <Alert color="red" role="alert">
        <Stack gap="sm" align="flex-start">
          <Text size="sm">{errorMessageWithWait(tabs.error)}</Text>
          <Button size="xs" variant="default" onClick={reload}>
            Try again
          </Button>
        </Stack>
      </Alert>
    );
  }

  const list = tabs.data.tabs;
  const lostTab = describeLostTab(list, tabId, tabName);
  const isListed = list.some((tab) => tab.id === tabId);
  return (
    <Stack gap="xs">
      {list.every((tab) => tab.isProtected) && (
        <Alert color="yellow" role="status">
          This file has no tab that can hold rows. Add one in Google Sheets, then reload the tabs.
        </Alert>
      )}
      <Group align="flex-end" gap="xs">
        <Select
          label="Tab"
          placeholder="Choose a tab"
          required
          flex="1 1 200px"
          allowDeselect={false}
          data={list.map((tab) => ({
            value: String(tab.id),
            label: describeTab(tab),
            disabled: tab.isProtected,
          }))}
          value={isListed ? String(tabId) : null}
          onChange={(value) => {
            const tab = list.find((item) => String(item.id) === value);
            if (tab !== undefined) onChange(tab);
          }}
          error={error ?? lostTab}
          styles={{ error: { overflowWrap: "anywhere" } }}
        />
        <Button variant="default" loading={tabs.isFetching} onClick={reload}>
          Reload tabs
        </Button>
      </Group>
      {tabs.isError && (
        <Text size="sm" c="red" role="alert">
          {errorMessageWithWait(tabs.error)}
        </Text>
      )}
      <Text size="sm" c="dimmed">
        Rows are added below the last row that has content. If the tab holds a table, they land
        under the table, not in it.
      </Text>
    </Stack>
  );
}
