import { describe, expect, it } from "vitest";

import type { PreviewTradesResponse } from "../../api/types";
import { envRelay, makeContext } from "../../test/fakeApi";
import { listSeenTrades } from "./seenTrades";

const RELAYS = [envRelay("ibkr"), { id: "3f9c", broker: "ibkr" as const, name: "Second account" }];
const TRADES: PreviewTradesResponse = {
  relays: [
    {
      relayId: "ibkr",
      broker: "ibkr",
      keepsLatestTrade: true,
      latestTrades: [{ isMadeUp: false, context: makeContext({ symbol: "AAA" }) }],
    },
    {
      relayId: "3f9c",
      broker: "ibkr",
      keepsLatestTrade: true,
      latestTrades: [
        {
          isMadeUp: true,
          context: makeContext({ symbol: "BBB" }, { id: "3f9c", broker: "ibkr" }),
        },
      ],
    },
  ],
  samples: [{ name: "stock_buy", context: makeContext() }],
};

describe("the trades to look at", () => {
  it("are the latest ones first, then the samples; a made-up one says so", () => {
    expect(listSeenTrades(TRADES, null, RELAYS).map((trade) => trade.name)).toEqual([
      "IBKR · flex · AAA",
      "Second account · flex · BBB (made up)",
      "Stock, bought · IBKR flex",
    ]);
  });

  it("are only those of the relays the notifier applies to, and always the samples", () => {
    expect(listSeenTrades(TRADES, ["3f9c"], RELAYS).map((trade) => trade.key)).toEqual([
      "latest/3f9c/flex",
      "sample/stock_buy",
    ]);
    expect(listSeenTrades(TRADES, [], RELAYS).map((trade) => trade.isSample)).toEqual([true]);
  });
});
