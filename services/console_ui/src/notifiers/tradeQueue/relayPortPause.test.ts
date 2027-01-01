import { expect, it } from "vitest";

import { makeGoogleSheetNotifier, makeNotifier } from "../../test/fakeApi";
import { formatTime } from "../format";
import type { QueuedNotifierTexts } from "./queuedNotifier";
import {
  describeRelayPortPause,
  describeTradesOfRelayPortPause,
  findComingPause,
  hasRelayPortPauseNote,
  relayPortPauseTitle,
} from "./relayPortPause";

const texts: QueuedNotifierTexts = {
  newTradesWhilePaused: "New trades are not sent.",
  whatToCheck: "Check your settings.",
  tradesNotKept: "",
  tradesKept: "",
  whatIsNotCovered: "",
};
const pause = { at: "2027-01-07T12:00:00Z", afterDays: 7 };

it("gives the day and the number of days", () => {
  expect(relayPortPauseTitle(pause)).toBe("RelayPort paused this notifier on 7 January");
  expect(describeRelayPortPause({ ...pause, afterDays: 30 })).toBe(
    "RelayPort paused it on 7 Jan: no trade could be written for 30 days",
  );
});

it.each([
  [0, ""],
  [1, " The trade that still waits is written if you do so before its time is up."],
  [1200, " The 1,200 trades that still wait are written if you do so before their time is up."],
  [null, " Trades that still wait are written if you do so before their time is up."],
])("says what becomes of the trades that wait (%j)", (waitingTradeCount, waiting) => {
  expect(
    describeTradesOfRelayPortPause(pause, { waitingTradeCount, isProblemShown: false, texts }),
  ).toBe(
    `No trade could be written for 7 days. New trades are not sent. Check your settings.${waiting}`,
  );
});

it("warns of a pause to come, but not while the notifier is off", () => {
  const pausesAt = "2027-01-07T12:00:00Z";
  const failing = makeGoogleSheetNotifier({ pausesAt });
  expect(findComingPause(failing)).toBe(
    `Will be paused after 7 Jan, ${formatTime(pausesAt)} if no trade can be written`,
  );
  expect(findComingPause({ ...failing, enabled: false })).toBeNull();
  expect(findComingPause(makeGoogleSheetNotifier())).toBeNull();
  expect(findComingPause(makeNotifier())).toBeNull();
});

it("has a note in the form for a pause that was made or is to come, and for no other", () => {
  const pausesAt = "2027-01-07T12:00:00Z";
  expect(hasRelayPortPauseNote(makeGoogleSheetNotifier({ pausesAt }))).toBe(true);
  expect(
    hasRelayPortPauseNote(makeGoogleSheetNotifier({ enabled: false, pausedByRelayPort: pause })),
  ).toBe(true);
  expect(hasRelayPortPauseNote(makeGoogleSheetNotifier({ enabled: false }))).toBe(false);
});
