// The console API contract, generated from the Pydantic models in
// services/relay_core/console/models.py (`make types`). Import the types
// from here, never by hand-writing a shape the backend also defines.
import type { BrokerRelay, ConsoleApi } from "@relayport/types";

export type Notifier = ConsoleApi.NotifierView;
export type NotifierCreate = ConsoleApi.NotifierCreate;
export type NotifierPatch = ConsoleApi.NotifierPatch;
export type NotifierListResponse = ConsoleApi.NotifierListResponse;
export type NotifierDeliverySummary = ConsoleApi.NotifierDeliverySummary;
export type NotifierTestResult = ConsoleApi.NotifierTestResult;
export type SecretStatus = ConsoleApi.SecretStatus;
export type SessionResponse = ConsoleApi.SessionResponse;
export type LoginRequest = ConsoleApi.LoginRequest;
export type RelayListResponse = ConsoleApi.RelayListResponse;
// Cross-relay primitives are exported once, by the shared namespace.
export type RelayName = BrokerRelay.RelayName;
export type ConsoleErrorResponse = ConsoleApi.ConsoleErrorResponse;
