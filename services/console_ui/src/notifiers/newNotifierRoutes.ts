import type { Notifier } from "../api/types";

type NotifierType = Notifier["type"];

/** The last part of the address of each type's empty form. */
const SLUGS: Record<NotifierType, string> = {
  webhook: "webhook",
  google_sheet: "google-sheet",
};

export function newNotifierPath(type: NotifierType): string {
  return `/notifiers/new/${SLUGS[type]}`;
}

/** Null for an address that names no type. */
export function findTypeOfSlug(slug: string | undefined): NotifierType | null {
  const types = Object.keys(SLUGS) as NotifierType[];
  return types.find((type) => SLUGS[type] === slug) ?? null;
}
