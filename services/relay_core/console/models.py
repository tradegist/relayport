"""Web console API contract.

!! UI CONTRACT — every type listed for this module in
!! ``schema_gen.py:SCHEMA_MODELS`` is exported to TypeScript (make types)
!! and imported by the web console frontend.

Secrets are write-only: request models accept them, response models only
ever carry a ``SecretStatus``. No response model may hold a secret value.
"""

from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.config import JsonDict

from relay_core.deliveries.trade_queue.limits import WriteLimit
from relay_core.notifier.base_record import NotifierType
from relay_core.notifier.google_sheet.settings import (
    GoogleConnectionId,
    GoogleFileId,
    GoogleSheetChoice,
    GoogleSheetSettings,
)
from relay_core.notifier.webhook.settings import (
    SigningSecret,
    WebhookSecrets,
    WebhookSettings,
    check_header_value,
)
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.context import UserCodeContext
from relay_core.user_code_sandbox.reply import Cell
from shared import RelayName, Source

from .auth.settings import MAX_PASSWORD_LENGTH

_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]

# Longest email address (RFC 5321), which is what users other than the admin
# will sign in with.
MAX_SIGN_IN_NAME_LENGTH = 254


def _validate_relays(relays: list[RelayId] | None) -> list[RelayId] | None:
    """``None`` means every relay; a list must name at least one, once each.

    The entries are relay ids. Whether each one is a relay of this instance
    is checked by the handlers, which know the running relays.
    """
    if relays is None:
        return None
    if not relays:
        raise ValueError("Select at least one relay, or apply to all relays")
    if len(set(relays)) != len(relays):
        raise ValueError("A relay is listed more than once")
    return relays


def _non_null_json_schema(schema: JsonDict) -> None:
    """Export a patch field that may be omitted but never be null.

    Such a field is typed ``X | None = None`` only so that ``None`` marks
    "omitted"; a model validator rejects an explicit null. Pydantic exports
    it as ``anyOf: [X, {"type": "null"}]`` with ``"default": null``, which
    would let the generated TypeScript send null. Keep only ``X``.

    ``SkipJsonSchema[None]`` is not used: it turns the field into a
    two-member union at validation time, whose errors name internal schema
    members (``settings.WebhookSettings.url``) and add "Input should be None".
    """
    variants = schema.get("anyOf")
    kept = [v for v in variants if v != {"type": "null"}] if isinstance(variants, list) else []
    only = kept[0] if len(kept) == 1 else None
    if not isinstance(variants, list) or len(variants) != 2 or not isinstance(only, dict):
        # Runs only while a JSON Schema is generated (make types), never on a request.
        raise RuntimeError(f"Expected an 'X | None' JSON schema for a patch field, got {schema}")
    del schema["anyOf"]
    schema.pop("default", None)
    schema.update(only)


# ── Shared pieces ────────────────────────────────────────────────────


class SecretStatus(BaseModel):
    """What the API reveals about a stored secret — never its value."""

    model_config = ConfigDict(extra="forbid")

    isSet: bool
    # Last characters of the stored value, only for secrets long enough
    # that revealing them does not help guess the rest. None otherwise.
    hint: str | None


# ── What every notifier type shares ──────────────────────────────────
#
# Each type subclasses these with its own ``type`` (a single-value ``Literal``,
# which tells the members of the unions below apart), ``settings`` and
# ``secrets``. They are not exported: a generated type lists every field.


class _NotifierCreateBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: NotifierType
    name: _Name
    enabled: bool
    # None = every relay, including relays added later.
    relays: list[RelayId] | None

    _check_relays = field_validator("relays")(_validate_relays)


class _NotifierPatchBase(BaseModel):
    """Only ``relays`` accepts null, here and in a subclass.

    The other optional fields reject it (see ``_no_null_for_required``), so
    their exported types must not offer it.
    """

    model_config = ConfigDict(extra="forbid")

    # Required: it says which fields the patch may hold. It must be the type
    # of the stored notifier, which never changes.
    type: NotifierType
    name: _Name | None = Field(default=None, json_schema_extra=_non_null_json_schema)
    enabled: bool | None = Field(default=None, json_schema_extra=_non_null_json_schema)
    relays: list[RelayId] | None = None

    _check_relays = field_validator("relays")(_validate_relays)

    @model_validator(mode="after")
    def _no_null_for_required(self) -> Self:
        for field in type(self).model_fields:
            if field == "relays":
                continue
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null — omit it to keep the stored value")
        return self


class _NotifierViewBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    type: NotifierType
    name: str
    enabled: bool
    relays: list[RelayId] | None


# ── Webhook notifier ─────────────────────────────────────────────────


class WebhookSecretsPatch(BaseModel):
    """Secret changes on update.

    For each field: omitted = keep the stored value, a string = replace it,
    explicit ``null`` = clear it. ``secret`` is required, so it cannot be
    cleared.
    """

    model_config = ConfigDict(extra="forbid")

    # Null is rejected below, so the exported type must not offer it.
    secret: SigningSecret | None = Field(default=None, json_schema_extra=_non_null_json_schema)
    headerValue: str | None = None

    _normalise_header_value = field_validator("headerValue")(check_header_value)

    @model_validator(mode="after")
    def _secret_cannot_be_cleared(self) -> "WebhookSecretsPatch":
        if "secret" in self.model_fields_set and self.secret is None:
            raise ValueError("The signing secret is required and cannot be cleared")
        return self


class WebhookSecretsView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secret: SecretStatus
    headerValue: SecretStatus


class WebhookNotifierCreate(_NotifierCreateBase):
    type: Literal["webhook"]
    settings: WebhookSettings
    secrets: WebhookSecrets


class WebhookNotifierPatch(_NotifierPatchBase):
    """Partial update. Omitted fields keep their stored value.

    ``type`` is required and must be the stored one. ``relays``
    distinguishes omitted (keep) from explicit ``null`` (every relay).
    ``settings`` replaces the whole settings object when present.
    """

    type: Literal["webhook"]
    settings: WebhookSettings | None = Field(
        default=None, json_schema_extra=_non_null_json_schema,
    )
    secrets: WebhookSecretsPatch | None = Field(
        default=None, json_schema_extra=_non_null_json_schema,
    )


class WebhookNotifierView(_NotifierViewBase):
    type: Literal["webhook"]
    settings: WebhookSettings
    secrets: WebhookSecretsView
    createdAt: str
    updatedAt: str


# ── Google Sheet notifier ────────────────────────────────────────────


class NotifierProblem(BaseModel):
    """Why a notifier's trades are not all written, in words for its owner."""

    model_config = ConfigDict(extra="forbid")

    # Can quote the user's code or a trade.
    message: str = Field(repr=False)
    # ISO-8601 UTC.
    at: str


class NotifierCodeStackFrame(BaseModel):
    """One call in the user's code."""

    model_config = ConfigDict(extra="forbid")

    # Null for a function without a name, and for the code itself.
    functionName: str | None = Field(repr=False)
    line: int


class NotifierCodeLine(BaseModel):
    """A line of the user's code, as it was when the code ran."""

    model_config = ConfigDict(extra="forbid")

    line: int
    text: str = Field(repr=False)


class NotifierCodeError(BaseModel):
    """The last error of a notifier's code. All of it can quote the code or a trade."""

    model_config = ConfigDict(extra="forbid")

    # What could not be done, such as for which trade the code failed.
    whatFailed: str = Field(repr=False)
    # What the code threw, or what stopped it.
    message: str = Field(repr=False)
    # Null when it is not known.
    line: int | None
    # The calls that led to it, the innermost one first. Empty when not known.
    stack: list[NotifierCodeStackFrame] = Field(repr=False)
    # The lines named by ``line`` and ``stack``, each once, in the order of the
    # code. One whose text is not known is left out.
    codeLines: list[NotifierCodeLine] = Field(repr=False)
    # ISO-8601 UTC.
    at: str


class NotifierLimitWait(BaseModel):
    """The limit that a notifier's trades wait for. Nothing is wrong."""

    model_config = ConfigDict(extra="forbid")

    limit: WriteLimit
    # When the next ones can be written. ISO-8601 UTC.
    until: str


class NotifierPauseByRelayPort(BaseModel):
    """RelayPort turned a notifier off because it wrote no trade for days."""

    model_config = ConfigDict(extra="forbid")

    # ISO-8601 UTC.
    at: str
    # How many days no trade could be written for.
    afterDays: int


class GoogleSheetNotifierCreate(_NotifierCreateBase):
    # No validation error may quote the code or an id.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    type: Literal["google_sheet"]
    # The relay checks all of it: the account, the file, the sheet and the code.
    settings: GoogleSheetChoice


class GoogleSheetNotifierPatch(_NotifierPatchBase):
    """Partial update. Omitted fields keep their stored value.

    ``settings`` replaces the whole choice when present. Only what changed in
    it is checked again.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    type: Literal["google_sheet"]
    settings: GoogleSheetChoice | None = Field(
        default=None, json_schema_extra=_non_null_json_schema,
    )


class GoogleSheetNotifierView(_NotifierViewBase):
    type: Literal["google_sheet"]
    settings: GoogleSheetSettings
    # When it was last turned on, ISO-8601 UTC. Null when that is not known: it
    # never was, or a database changed by hand does not say.
    turnedOnAt: str | None
    # What last went wrong. Null when nothing did since the last success or since
    # it was turned on, and when the deliveries db cannot be read.
    lastProblem: NotifierProblem | None
    # Kept until a trade is written and none that failed still waits. Null when
    # there is none, when its owner does not want it saved, and when the
    # deliveries db cannot be read.
    lastCodeError: NotifierCodeError | None
    # Trades that wait to be written. Null when the deliveries db cannot be read.
    waitingTradeCount: int | None
    # Null when they wait for no limit, and when the deliveries db cannot be read.
    limitWait: NotifierLimitWait | None
    # Null while the notifier is on, and when its owner turned it off.
    pausedByRelayPort: NotifierPauseByRelayPort | None
    # When RelayPort pauses it unless a trade is written. Null until its owner had
    # to be warned, about a day before, and when the deliveries db cannot be read.
    # ISO-8601 UTC.
    pausesAt: str | None
    createdAt: str
    updatedAt: str


# Unions told apart by ``type`` — they grow as notifier backends are added.
# Parse one with ``notifiers.parsing``, which keeps the field paths of its
# errors free of the union's own.
NotifierCreate = Annotated[
    WebhookNotifierCreate | GoogleSheetNotifierCreate, Field(discriminator="type"),
]
NotifierPatch = Annotated[
    WebhookNotifierPatch | GoogleSheetNotifierPatch, Field(discriminator="type"),
]
NotifierView = Annotated[
    WebhookNotifierView | GoogleSheetNotifierView, Field(discriminator="type"),
]


# ── Notifier endpoints ───────────────────────────────────────────────


class NotifierDeliverySummary(BaseModel):
    """What the deliveries db holds for one notifier.

    Counts cover the deliveries db's retention period (``DELIVERY_RETENTION_DAYS``)
    unless stated otherwise.
    """

    model_config = ConfigDict(extra="forbid")

    # Outcome of the most recently updated delivery. Deliveries skipped
    # because the notifier was paused are left out; null when there is no
    # other kind.
    lastState: Literal["delivered", "retrying", "failed"] | None
    # When that delivery was last updated, ISO-8601 UTC. Null with lastState.
    lastAt: str | None
    # Deliveries waiting for their next retry right now.
    retryingCount: int
    # Deliveries the relay gave up on in the last 24 hours: the trades are
    # marked processed and this notifier never accepted them. A failure the
    # relay is still going to send again is not counted.
    notDeliveredLast24hCount: int


class NotifierListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notifiers: list[NotifierView]
    # Notifier id → its delivery summary. A notifier with no recorded
    # delivery has no entry. Null when the deliveries db could not be
    # read: the console must then show the delivery status as unknown, not
    # as "no deliveries".
    deliverySummaries: dict[str, NotifierDeliverySummary] | None
    # The types a notifier can be added of. Google Sheet is left out while
    # this deployment has no Google client.
    availableTypes: list[NotifierType]
    # True while DEBUG_WEBHOOK_PATH routes every delivery to the debug
    # inbox — the configured destinations shown are not where trades go.
    debugOverrideActive: bool


class NotifierTestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    # Human-readable outcome. Never contains the destination URL or a secret.
    detail: str
    durationMs: int


# ── Session endpoints ────────────────────────────────────────────────


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # What the user signs in with: the admin's CONSOLE_USER. Compared
    # without regard to case.
    signInName: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=MAX_SIGN_IN_NAME_LENGTH,
        ),
    ]
    # Never trimmed. The length is capped because every submitted password
    # is hashed.
    password: Annotated[
        str, StringConstraints(min_length=1, max_length=MAX_PASSWORD_LENGTH),
    ]


class SessionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authenticated: bool
    # Who is signed in: a permanent, random id, so that a page can tell when
    # another user signed in.
    userId: str
    # ISO-8601 UTC.
    expiresAt: str


# ── Relay endpoints ──────────────────────────────────────────────────


class RelaySummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # What a notifier's ``relays`` lists. A relay defined in env has its env
    # name as id (``ibkr``).
    id: RelayId
    # The broker it connects to, and the ``broker`` field of its payloads.
    # Several relays may share one.
    broker: RelayName
    # Its label. A relay defined in env has none of its own: it is its id.
    name: str


class RelayListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relays: list[RelaySummary]


class RelaySettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Whether the relay keeps the latest trade it sent from each source, for
    # the preview. False deletes what is stored for it.
    keepsLatestTrade: StrictBool


class RelaySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: RelayId
    keepsLatestTrade: bool


# ── Sandbox code endpoints ───────────────────────────────────────────
#
# For the code a user writes to turn a trade into cells. A trade, the code, a
# cell and an error text can all hold account data: none has a repr, and no
# validation error quotes one.
_SANDBOX_CODE_CONFIG = ConfigDict(extra="forbid", hide_input_in_errors=True)

# A stock buy, a stock sell in two fills, an option, a crypto trade.
SampleTradeName = Literal["stock_buy", "stock_sell", "option", "crypto"]


class PreviewSampleTrade(BaseModel):
    """An invented trade, as the code reads it."""

    model_config = _SANDBOX_CODE_CONFIG

    name: SampleTradeName
    context: UserCodeContext = Field(repr=False)


class PreviewLatestTrade(BaseModel):
    """The latest trade a relay sent from one source (``trade.source``)."""

    model_config = _SANDBOX_CODE_CONFIG

    # Development only: sent with the fake-fill route.
    isMadeUp: bool
    # What the code reads. The trade's ``raw`` is the first fill's, while the
    # amounts cover ``fillCount`` fills.
    context: UserCodeContext = Field(repr=False)


class RelayPreviewTrades(BaseModel):
    model_config = _SANDBOX_CODE_CONFIG

    relayId: RelayId
    broker: RelayName
    # False: the owner turned it off, and ``latestTrades`` stays empty.
    keepsLatestTrade: bool
    # One per source, newest first. Empty until the relay sends a trade.
    latestTrades: list[PreviewLatestTrade]


class PreviewTradesResponse(BaseModel):
    model_config = _SANDBOX_CODE_CONFIG

    relays: list[RelayPreviewTrades]
    samples: list[PreviewSampleTrade]


class SandboxCodePreviewRequest(BaseModel):
    model_config = _SANDBOX_CODE_CONFIG

    # The body of a JavaScript function that returns the cells of one trade.
    sandboxCode: str = Field(repr=False)
    # The relays whose latest trades the code runs on, next to the samples.
    # Null = every relay. One the caller does not run is ignored.
    relays: list[RelayId] | None


class SandboxCodeError(BaseModel):
    """Why the code gave nothing. The text comes from the user's code."""

    model_config = _SANDBOX_CODE_CONFIG

    message: str = Field(repr=False)
    # The line of the code, when known.
    line: int | None


class PreviewedTrade(BaseModel):
    """Which trade a result is for."""

    model_config = _SANDBOX_CODE_CONFIG

    # Null for a latest trade.
    sampleName: SampleTradeName | None
    isMadeUp: bool
    relayId: RelayId
    broker: RelayName
    source: Source
    symbol: str = Field(repr=False)
    # As in the trade: ISO-8601 UTC without a suffix, empty when it has none.
    timestamp: str
    # More than one: ``raw`` is the first fill's, while the amounts cover all.
    fillCount: int


class SandboxCodePreviewResult(BaseModel):
    """What the code gave for one trade: either ``cells`` or an ``error``."""

    model_config = _SANDBOX_CODE_CONFIG

    trade: PreviewedTrade
    cells: list[Cell] | None = Field(repr=False)
    error: SandboxCodeError | None


class SandboxCodePreviewResponse(BaseModel):
    model_config = _SANDBOX_CODE_CONFIG

    # The samples, then the latest trades, newest first. Empty with ``error``.
    results: list[SandboxCodePreviewResult]
    # When the code failed as a whole: it does not parse, or ran out of time.
    error: SandboxCodeError | None
    # The oldest latest trades, which did not fit in one run.
    leftOutTradeCount: int


# ── Google account endpoints ─────────────────────────────────────────

# ``choose_spreadsheet``: sign in and pick a Google Sheet, which connects the
# account if it is not yet. ``reconnect``: repair a connection that ended.
GoogleSignInPurpose = Literal["choose_spreadsheet", "reconnect"]


class GoogleSignInRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: GoogleSignInPurpose
    # The connection to reconnect: required then. With ``choose_spreadsheet``,
    # the account Google's page proposes first.
    connectionId: GoogleConnectionId | None = None

    @model_validator(mode="after")
    def _require_connection_to_reconnect(self) -> Self:
        if self.purpose == "reconnect" and self.connectionId is None:
            raise ValueError("connectionId is required to reconnect a Google account")
        return self


class GoogleSignInStarted(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Names this sign-in to the console's windows. Not a secret, unlike the
    # ``state`` in the address, which begins with it.
    attemptId: str
    # Google's sign-in page, to open in a popup.
    address: str = Field(repr=False)
    # ISO-8601 UTC. The sign-in must be completed before.
    expiresAt: str


class GoogleSignInComplete(BaseModel):
    """What Google put in the address of the return page."""

    model_config = ConfigDict(extra="forbid")

    state: Annotated[str, StringConstraints(min_length=1, max_length=200)] = Field(repr=False)
    code: Annotated[str, StringConstraints(min_length=1, max_length=2048)] = Field(repr=False)
    # The picked file. Absent when none was picked. Not used when reconnecting:
    # the relay then checks the file of every notifier of the account.
    fileId: GoogleFileId | None = Field(default=None, repr=False)


class GoogleConnectionNotifier(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str


class GoogleConnectionView(BaseModel):
    """A Google account the user connected. Never holds a token."""

    model_config = ConfigDict(extra="forbid")

    id: str
    email: str = Field(repr=False)
    # ISO-8601 UTC, all three.
    createdAt: str
    # The last sign-in.
    connectedAt: str
    # When Google ended RelayPort's access: the account must be reconnected.
    # Null while it works.
    endedAt: str | None
    # Those that write with this account, paused ones too: a disconnect stops them.
    notifiers: list[GoogleConnectionNotifier]


class GoogleConnectionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connections: list[GoogleConnectionView]


class GoogleSpreadsheet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(repr=False)
    name: str = Field(repr=False)


class GoogleFileProblem(BaseModel):
    """Why a notifier may not write to its Google Sheet after a reconnection."""

    model_config = ConfigDict(extra="forbid")

    notifierId: str
    notifierName: str
    # False when Google was not asked, or gave no usable answer: the file may be fine.
    wasChecked: bool
    message: str


class GoogleSignInResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection: GoogleConnectionView
    # The chosen file, checked. Null after reconnecting.
    spreadsheet: GoogleSpreadsheet | None
    # After reconnecting: the notifiers whose file is refused or was not
    # checked. Empty after choosing a file.
    fileProblems: list[GoogleFileProblem]


class GoogleListedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(repr=False)
    name: str = Field(repr=False)
    # Rows cannot be added to it with this Google account.
    isViewOnly: bool


class GoogleAccountFiles(BaseModel):
    """The Google Sheets one account gave RelayPort, the last changed first."""

    model_config = ConfigDict(extra="forbid")

    connectionId: str
    email: str = Field(repr=False)
    files: list[GoogleListedFile]
    # False when some files are missing from the list.
    isComplete: bool
    # Why Google could not be asked. Null when it answered.
    error: str | None


class GoogleFileListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Without the accounts whose access ended.
    accounts: list[GoogleAccountFiles]


class GoogleFileSheetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # From the browser, where Google put it. The relay checks the file itself.
    fileId: GoogleFileId = Field(repr=False)


class GoogleFileSheet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Google's id of the sheet, which renaming does not change.
    id: int
    title: str = Field(repr=False)
    isHidden: bool
    # The whole sheet is protected against this Google account.
    isProtected: bool


class GoogleFileSheetsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spreadsheet: GoogleSpreadsheet
    sheets: list[GoogleFileSheet]


# ── Errors ───────────────────────────────────────────────────────────


class ConsoleErrorResponse(BaseModel):
    """Body of every non-2xx console API response."""

    model_config = ConfigDict(extra="forbid")

    error: str
    # What the user has to change: dotted field path → message (e.g.
    # ``settings.url``). Absent when it is no field of the request.
    fields: dict[str, str] | None = None
