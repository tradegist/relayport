import type { GoogleSheetNotifier } from "../../api/types";
import { RelayPortPauseNote } from "../tradeQueue/RelayPortPauseNote";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import { SHEET_QUEUE_TEXTS } from "./sheetNotifierTexts";
import { useSheetAccess } from "./useSheetAccess";

interface SheetPauseNoteProps {
  notifier: GoogleSheetNotifier;
  values: GoogleSheetFormValues;
}

/** The note about a pause by RelayPort, which offers no try while the account or the file is refused. */
export function SheetPauseNote({ notifier, values }: SheetPauseNoteProps) {
  const { isUsable } = useSheetAccess(values);
  return (
    <RelayPortPauseNote notifier={notifier} texts={SHEET_QUEUE_TEXTS} isTryOffered={isUsable} />
  );
}
