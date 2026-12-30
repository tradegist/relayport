import type { UserCodeContext } from "../../api/types";

/**
 * What the code box says about the fields of `$context`. The names, the kinds
 * and whether a field can be empty are checked against the generated type: a
 * field added, removed or changed in the backend fails the typecheck here.
 */

type KindOf<Value> = [Value] extends [string]
  ? "text"
  : [Value] extends [number]
    ? "number"
    : [Value] extends [readonly unknown[]]
      ? "list"
      : "object";

interface DescriptionOf<Value> {
  kind: KindOf<NonNullable<Value>>;
  canBeEmpty: null extends Value ? true : false;
  about: string;
}

type Descriptions<Shape> = { [Field in keyof Shape]-?: DescriptionOf<Shape[Field]> };

export interface FieldDescription {
  kind: "text" | "number" | "list" | "object";
  canBeEmpty: boolean;
  about: string;
}

const CONTEXT: Descriptions<UserCodeContext> = {
  trade: { kind: "object", canBeEmpty: false, about: "The trade the code runs for." },
  relay: { kind: "object", canBeEmpty: false, about: "The relay the trade came from." },
};

const RELAY: Descriptions<UserCodeContext["relay"]> = {
  id: { kind: "text", canBeEmpty: false, about: "The id of the relay." },
  broker: { kind: "text", canBeEmpty: false, about: "The broker, such as ibkr." },
};

const TRADE: Descriptions<UserCodeContext["trade"]> = {
  symbol: { kind: "text", canBeEmpty: false, about: "What was traded, such as AAPL." },
  side: { kind: "text", canBeEmpty: false, about: "buy or sell." },
  volume: {
    kind: "number",
    canBeEmpty: false,
    about: "How much was traded: above 0 for a buy, below 0 for a sell.",
  },
  price: { kind: "number", canBeEmpty: false, about: "The average price of one unit." },
  cost: {
    kind: "number",
    canBeEmpty: false,
    about: "The money that moved: below 0 for a buy, above 0 for a sell.",
  },
  fee: { kind: "number", canBeEmpty: false, about: "What the broker charged, never below 0." },
  currency: { kind: "text", canBeEmpty: true, about: "The currency, such as USD." },
  timestamp: { kind: "text", canBeEmpty: false, about: "When it was traded." },
  assetClass: {
    kind: "text",
    canBeEmpty: false,
    about: "equity, option, crypto, future, forex or other.",
  },
  orderType: { kind: "text", canBeEmpty: true, about: "The kind of order, such as limit." },
  option: { kind: "object", canBeEmpty: true, about: "The contract. Only an option has one." },
  orderId: { kind: "text", canBeEmpty: false, about: "The broker's id of the order." },
  fillCount: { kind: "number", canBeEmpty: false, about: "How many fills the trade is made of." },
  execIds: { kind: "list", canBeEmpty: false, about: "The broker's id of each fill." },
  source: { kind: "text", canBeEmpty: false, about: "How the trade reached RelayPort." },
  fxRate: {
    kind: "number",
    canBeEmpty: true,
    about: "Multiply the cost by it to get the cost in your own currency.",
  },
  fxRateBase: { kind: "text", canBeEmpty: true, about: "Your own currency, for the rate." },
  fxRateSource: { kind: "text", canBeEmpty: true, about: "historical or latest." },
  raw: {
    kind: "object",
    canBeEmpty: false,
    about: "What the broker sent. Its fields depend on the broker and the source.",
  },
};

const OPTION: Descriptions<NonNullable<UserCodeContext["trade"]["option"]>> = {
  rootSymbol: { kind: "text", canBeEmpty: false, about: "The symbol the option is on." },
  type: { kind: "text", canBeEmpty: false, about: "call or put." },
  strike: { kind: "number", canBeEmpty: false, about: "The strike price." },
  expiryDate: { kind: "text", canBeEmpty: false, about: "The last trading day." },
};

/** The path of a value inside `$context`: `["trade", "raw", "accountId"]`. */
export type ContextPath = readonly (string | number)[];

/** By path. Every object of the interface is here, except `raw` and what is in it. */
const OBJECTS = new Map<string, ReadonlyMap<string, FieldDescription>>(
  Object.entries({
    "": CONTEXT,
    trade: TRADE,
    "trade.option": OPTION,
    relay: RELAY,
  }).map(([path, fields]) => [path, new Map(Object.entries(fields))]),
);

/** The fields of the object at *path*. Null when the interface does not say. */
export function findKnownFields(path: ContextPath): ReadonlyMap<string, FieldDescription> | null {
  return OBJECTS.get(path.join(".")) ?? null;
}

/** Whether *path* is `raw`, or in it: nobody but the broker says what is there. */
export function isInRaw(path: ContextPath): boolean {
  return path[0] === "trade" && path[1] === "raw";
}

/** Whether nothing may be at *path*, so that what follows needs a `?.`. */
export function canBeMissing(path: ContextPath): boolean {
  if (isInRaw(path)) return path.length > 2;
  const name = path.at(-1);
  if (typeof name !== "string") return true;
  return findKnownFields(path.slice(0, -1))?.get(name)?.canBeEmpty ?? true;
}
