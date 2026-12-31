"""What a user reads when Google cannot be used, wherever they meet it.

Of a file or a sheet that cannot be used, ``FileRefusedError`` says why itself.
"""

ACCOUNT_DISCONNECTED = "This Google account is not connected. Choose the Google Sheet again"
ACCESS_ENDED = "RelayPort no longer has access to this Google account. Reconnect it"
GOOGLE_NOT_SET_UP = "Google is not set up on this RelayPort"
CLIENT_REFUSED = "Google refuses this RelayPort. Its administrator was told"
GOOGLE_UNAVAILABLE = "Google did not answer as expected. Try again later"
TOO_MANY_REQUESTS = "Too many requests to Google at the moment. Try again in a minute"
# Of a file, after a reconnection.
FILE_NOT_CHECKED = (
    "This Google Sheet could not be checked. If rows are missing, choose it again"
)

# Of a write.
ROWS_REFUSED = (
    "Google refused the rows. The Google Sheet may be full: it can hold 10 million cells"
)
WRITE_NOT_ANSWERED = "Google did not answer. The rows may be in the Google Sheet"
