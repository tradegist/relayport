import { expect, it } from "vitest";

import { describeLimitWait, describeNextWrite } from "./limitWait";

const until = "2026-06-01T12:20:00Z";
const time = new Date(until).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

it("gives the time of the next ones for the limit of an hour", () => {
  const wait = { limit: "rows_per_hour", until } as const;
  expect(describeLimitWait(wait, 1240)).toBe(
    "1,240 trades wait. At most 1,000 rows are written per hour.",
  );
  expect(describeNextWrite(wait, 1240)).toBe(`Next ones at about ${time}`);
});

it.each([
  [40, "40 trades wait.", "They are written shortly"],
  [1, "1 trade waits.", "It is written shortly"],
  [null, "Some trades wait.", "They are written shortly"],
])("needs no time for the limit of a minute (%j wait)", (count, waiting, next) => {
  const wait = { limit: "writes_per_minute", until } as const;
  expect(describeLimitWait(wait, count)).toBe(
    `${waiting} Too many rows were sent in the last minute.`,
  );
  expect(describeNextWrite(wait, count)).toBe(next);
});
