import type {
  PreviewTradesResponse,
  RelayId,
  RelayPreviewTrades,
  RelaySummary,
  SampleTradeName,
  SandboxCodePreviewResult,
} from "../../api/types";
import type { SeenContext } from "../../components/codeEditor/contextPaths";
import { brokerLabel, relayLabelOfId } from "../format";

const SAMPLE_LABELS: Record<SampleTradeName, string> = {
  stock_buy: "Stock, bought",
  stock_sell: "Stock, sold",
  option: "Option",
  crypto: "Crypto",
};

/** A trade the user can look at while they write their code. */
export interface SeenTrade extends SeenContext {
  key: string;
  /** What the chooser calls it. */
  name: string;
  isSample: boolean;
}

/** The relays the notifier applies to. *scope* null: all of them. */
export function findRelaysInScope(
  trades: PreviewTradesResponse,
  scope: readonly RelayId[] | null,
): RelayPreviewTrades[] {
  return trades.relays.filter((relay) => scope === null || scope.includes(relay.relayId));
}

/** The latest trades of the relays in *scope*, then the samples. */
export function listSeenTrades(
  trades: PreviewTradesResponse,
  scope: readonly RelayId[] | null,
  relays: readonly RelaySummary[],
): SeenTrade[] {
  const latest = findRelaysInScope(trades, scope).flatMap((relay) =>
    relay.latestTrades.map(({ context, isMadeUp }) => {
      const label = `${relayLabelOfId(relay.relayId, relays)} · ${context.trade.source}`;
      return {
        key: `latest/${relay.relayId}/${context.trade.source}`,
        label,
        name: `${label} · ${context.trade.symbol}${isMadeUp ? " (made up)" : ""}`,
        context,
        isSample: false,
      };
    }),
  );
  const samples = trades.samples.map(({ name, context }) => ({
    key: `sample/${name}`,
    label: `${brokerLabel(context.relay.broker)} · ${context.trade.source} (sample)`,
    name: `${SAMPLE_LABELS[name]} · ${brokerLabel(context.relay.broker)} ${context.trade.source}`,
    context,
    isSample: true,
  }));
  return [...latest, ...samples];
}

/** Which trade a row of the preview is for. */
export function describePreviewedTrade(
  { trade }: SandboxCodePreviewResult,
  relays: readonly RelaySummary[],
): string {
  if (trade.sampleName !== null) return `Sample: ${SAMPLE_LABELS[trade.sampleName]}`;
  const relay = relayLabelOfId(trade.relayId, relays);
  return `${relay} · ${trade.source} · ${trade.symbol}${trade.isMadeUp ? " (made up)" : ""}`;
}
