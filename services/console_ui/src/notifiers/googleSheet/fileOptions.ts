import type { GoogleAccountFiles } from "../../api/types";

/** A Google Sheet the form can write to, with the account it is reached with. */
export interface ChosenFile {
  connectionId: string;
  fileId: string;
  fileName: string;
}

export interface FileOption {
  value: string;
  label: string;
  disabled: boolean;
}

/** The files of one account. */
export interface FileOptionGroup {
  group: string;
  items: FileOption[];
}

/** Two accounts can hold the same file: the account is a part of the value. */
export function toFileValue(file: { connectionId: string; fileId: string }): string {
  return `${file.connectionId}/${file.fileId}`;
}

/**
 * The files to choose from, by account. The current file is always one of
 * them: Google may leave it out, and its account may no longer be connected.
 */
export function buildFileOptions(
  accounts: readonly GoogleAccountFiles[],
  current: (ChosenFile & { email: string | undefined }) | null,
): (FileOption | FileOptionGroup)[] {
  const groups: FileOptionGroup[] = accounts.map((account) => ({
    group: account.email,
    items: account.files.map((file) => ({
      value: toFileValue({ connectionId: account.connectionId, fileId: file.id }),
      label: file.isViewOnly ? `${file.name} (view only, you cannot edit it)` : file.name,
      disabled: file.isViewOnly,
    })),
  }));
  const options = groups.filter(({ items }) => items.length > 0);
  if (current === null) return options;

  const value = toFileValue(current);
  if (options.some(({ items }) => items.some((item) => item.value === value))) return options;
  const option = { value, label: current.fileName, disabled: false };
  if (current.email === undefined) return [option, ...options];
  const own = accounts.findIndex((account) => account.connectionId === current.connectionId);
  const ownGroup = groups[own];
  if (ownGroup === undefined) return [{ group: current.email, items: [option] }, ...options];
  return groups
    .map((group) => (group === ownGroup ? { ...group, items: [option, ...group.items] } : group))
    .filter(({ items }) => items.length > 0);
}

/** The file a value of `buildFileOptions` stands for. Undefined when it is no longer listed. */
export function findListedFile(
  accounts: readonly GoogleAccountFiles[],
  value: string | null,
): ChosenFile | undefined {
  for (const { connectionId, files } of accounts) {
    const file = files.find((item) => toFileValue({ connectionId, fileId: item.id }) === value);
    if (file !== undefined) return { connectionId, fileId: file.id, fileName: file.name };
  }
  return undefined;
}
