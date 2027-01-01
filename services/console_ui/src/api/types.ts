// The console API contract, generated from the Pydantic models in
// services/relay_core/console/models.py (`make types`). Import the types
// from here, never by hand-writing a shape the backend also defines.
import type { BrokerRelay, ConsoleApi } from "@relayport/types";

export type Notifier = ConsoleApi.NotifierView;
export type NotifierCreate = ConsoleApi.NotifierCreate;
export type NotifierPatch = ConsoleApi.NotifierPatch;
/** The parts of the contract that only one type of notifier has. */
export type WebhookNotifier = ConsoleApi.WebhookNotifierView;
export type WebhookNotifierCreate = ConsoleApi.WebhookNotifierCreate;
export type WebhookNotifierPatch = ConsoleApi.WebhookNotifierPatch;
export type GoogleSheetNotifier = ConsoleApi.GoogleSheetNotifierView;
export type GoogleSheetNotifierCreate = ConsoleApi.GoogleSheetNotifierCreate;
export type GoogleSheetNotifierPatch = ConsoleApi.GoogleSheetNotifierPatch;
export type GoogleSheetChoice = ConsoleApi.GoogleSheetChoice;
export type NotifierListResponse = ConsoleApi.NotifierListResponse;
export type NotifierDeliverySummary = ConsoleApi.NotifierDeliverySummary;
/** The last error of the code of a notifier that runs the user's code. */
export type NotifierCodeError = ConsoleApi.NotifierCodeError;
export type NotifierTestResult = ConsoleApi.NotifierTestResult;
export type SecretStatus = ConsoleApi.SecretStatus;
export type SessionResponse = ConsoleApi.SessionResponse;
export type LoginRequest = ConsoleApi.LoginRequest;
export type RelayListResponse = ConsoleApi.RelayListResponse;
export type RelaySummary = ConsoleApi.RelaySummary;
/** What identifies a relay, and what a notifier's `relays` lists. Never a label: show `relayLabel()`. */
export type RelayId = RelaySummary["id"];
// Cross-relay primitives are exported once, by the shared namespace.
// A broker: several relays can connect to the same one.
export type RelayName = BrokerRelay.RelayName;
export type GoogleAccount = ConsoleApi.GoogleConnectionView;
export type GoogleConnectionListResponse = ConsoleApi.GoogleConnectionListResponse;
export type GoogleFileProblem = ConsoleApi.GoogleFileProblem;
export type GoogleAccountFiles = ConsoleApi.GoogleAccountFiles;
export type GoogleFileListResponse = ConsoleApi.GoogleFileListResponse;
export type GoogleListedFile = ConsoleApi.GoogleListedFile;
export type GoogleFileSheet = ConsoleApi.GoogleFileSheet;
export type GoogleFileSheetsResponse = ConsoleApi.GoogleFileSheetsResponse;
export type GoogleSignInRequest = ConsoleApi.GoogleSignInRequest;
export type GoogleSignInStarted = ConsoleApi.GoogleSignInStarted;
export type GoogleSignInComplete = ConsoleApi.GoogleSignInComplete;
export type GoogleSignInResult = ConsoleApi.GoogleSignInResult;
export type RelaySettings = ConsoleApi.RelaySettings;
export type PreviewTradesResponse = ConsoleApi.PreviewTradesResponse;
export type RelayPreviewTrades = ConsoleApi.RelayPreviewTrades;
export type SandboxCodePreviewRequest = ConsoleApi.SandboxCodePreviewRequest;
export type SandboxCodePreviewResponse = ConsoleApi.SandboxCodePreviewResponse;
export type SandboxCodePreviewResult = ConsoleApi.SandboxCodePreviewResult;
export type SampleTradeName = ConsoleApi.PreviewSampleTrade["name"];
/** What a user's code reads as `$context`. */
export type UserCodeContext = ConsoleApi.UserCodeContext;
export type ConsoleErrorResponse = ConsoleApi.ConsoleErrorResponse;
