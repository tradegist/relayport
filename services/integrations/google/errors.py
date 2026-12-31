"""What can go wrong with Google, by what can be done about it.

A message holds an HTTP status and Google's reason codes only. It can be
logged: it never holds a token, a code, a file id, an email address or
Google's own message, which can quote any of them.
"""


class GoogleError(Exception):
    """Base of everything a call to Google can end with."""


class GoogleUnavailableError(GoogleError):
    """Temporary: no answer, an error of Google's own, a quota, or an answer
    that cannot be understood. Trying again later may work."""


class GoogleTooManyRequestsError(GoogleUnavailableError):
    """Too many requests were sent: what was asked was not done. Not a failure of
    the user's: it can be asked again after ``wait_s`` seconds."""

    def __init__(self, message: str, *, wait_s: float = 60.0) -> None:
        super().__init__(message)
        self.wait_s = wait_s


class GoogleNotReachedError(GoogleUnavailableError):
    """No connection to Google could be opened: nothing was sent."""


class GoogleNoAnswerError(GoogleUnavailableError):
    """The request was sent and no answer came. Google may have done what it asks.

    Also a 502, 503 or 504 to a write (``sheets.append_rows``).
    """


class GoogleAnswerCutOffError(GoogleUnavailableError):
    """Google answered with ``status``, and the rest of its answer could not be read."""

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class GoogleClientRefusedError(GoogleError):
    """Google refuses this deployment's client or project. Only the host can
    fix it: no user did anything wrong."""


class GrantRefusedError(GoogleError):
    """Google refuses the code or the refresh token (``invalid_grant``)."""


class AccessTokenRefusedError(GoogleError):
    """Google refuses the access token. A new one may be accepted."""


class FileRefusedError(GoogleError):
    """The user must choose another file, or change this one.

    ``user_message`` says why, and is written for the user.
    """

    def __init__(self, user_message: str) -> None:
        super().__init__("file refused")
        self.user_message = user_message


class SheetRefusedError(FileRefusedError):
    """The file can be used, and the chosen sheet cannot."""


class RowsRefusedError(GoogleError):
    """Google refuses the rows and only its message says why: the sheet is gone
    or protected, or the spreadsheet takes no more. ``sheets.check_sheet`` tells."""


class ScopeNotGrantedError(GoogleError):
    """The user signed in without giving access to the files they pick."""


class GoogleNotConfiguredError(GoogleError):
    """This deployment has no Google OAuth client."""


class ConnectionNotFoundError(GoogleError):
    """The owner has no connection with that id."""


class ConnectionEndedError(GoogleError):
    """The user must reconnect this Google account."""


class ConnectionJustEndedError(ConnectionEndedError):
    """This request found that Google ended the access, and recorded it.

    Raised once for each time an access ends.
    """

    def __init__(self, connection_id: str) -> None:
        super().__init__("the connection has ended")
        self.connection_id = connection_id


class WrongAccountError(GoogleError):
    """The user reconnected with another Google account than the connection's."""


class SignInOverlapsDisconnectError(GoogleError):
    """The account was disconnected after this sign-in began.

    A revocation ends every token our project holds for the account, so the
    ones this sign-in got may already be dead.
    """
