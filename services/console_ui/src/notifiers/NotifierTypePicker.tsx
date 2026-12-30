import { Card, SimpleGrid, Text } from "@mantine/core";
import { Link } from "react-router";

import type { Notifier, NotifierListResponse } from "../api/types";
import { typeLabel } from "./format";
import { newNotifierPath } from "./newNotifierRoutes";

const DESCRIPTIONS: Record<Notifier["type"], string> = {
  webhook: "Sends each trade to a URL, as signed JSON.",
  google_sheet: "Adds one row per trade to a Google Sheet.",
};

/** The first step of adding a notifier, when there is more than one type. */
export function NotifierTypePicker({
  availableTypes,
}: {
  availableTypes: NotifierListResponse["availableTypes"];
}) {
  return (
    <SimpleGrid cols={{ base: 1, xs: 2 }}>
      {availableTypes.map((type) => (
        <Card
          key={type}
          component={Link}
          to={newNotifierPath(type)}
          withBorder
          padding="md"
          aria-label={typeLabel(type)}
          aria-describedby={`about-${type}`}
        >
          <Text fw={600}>{typeLabel(type)}</Text>
          <Text size="sm" c="dimmed" id={`about-${type}`}>
            {DESCRIPTIONS[type]}
          </Text>
        </Card>
      ))}
    </SimpleGrid>
  );
}
