import { ActionIcon, Group, Text, Tooltip } from "@mantine/core";
import { IconRefresh } from "@tabler/icons-react";
import { useEffect, useState } from "react";

/** "8s ago", "3 min ago", "2 h ago", "5 days ago". */
export function relativeAge(fromMs: number, nowMs: number): string {
  const seconds = Math.max(0, Math.floor((nowMs - fromMs) / 1000));
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} h ago`;
  // From 48 h on, so always plural.
  return `${Math.floor(hours / 24)} days ago`;
}

/** Re-renders its caller once a second with the current time. */
export function useNow(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => {
      setNow(Date.now());
    }, 1000);
    return () => {
      window.clearInterval(timer);
    };
  }, []);
  return now;
}

interface FreshnessProps {
  /** When the data on screen was last read; 0 before the first read. */
  updatedAt: number;
  isFetching: boolean;
  onRefresh: () => void;
}

export function Freshness({ updatedAt, isFetching, onRefresh }: FreshnessProps) {
  const now = useNow();
  return (
    <Group gap={6} wrap="nowrap">
      {updatedAt > 0 && (
        <Text size="sm" c="dimmed" visibleFrom="xs">
          Updated {relativeAge(updatedAt, now)}
        </Text>
      )}
      <Tooltip label="Refresh">
        <ActionIcon
          variant="subtle"
          color="gray"
          aria-label="Refresh"
          loading={isFetching}
          onClick={onRefresh}
        >
          <IconRefresh size={18} />
        </ActionIcon>
      </Tooltip>
    </Group>
  );
}
