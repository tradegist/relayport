"""The emails that tell the host when the requests to Google are too many.

Two different things: the deployment's own totals are used up
(``request_limits``), or Google itself refused a request. Both stop a write of
trades or a request of the console, and only the host can change it.
"""

import threading
import time
from collections.abc import Callable

from relay_core.deliveries.trade_queue.alerts import alert_host

from .request_limits import MAX_OTHER_READS, MAX_WRITES, DeploymentTotal

# In memory: a restart may send one more.
_TOTAL_EMAIL_INTERVAL_S = 24 * 3600

# For the totals, which count the requests to the Sheets API only.
_ASK_GOOGLE = (
    "To allow more, ask Google for a larger quota: in the Google Cloud console of the "
    "project, open \"Quotas & System Limits\" and choose the Google Sheets API, then "
    "\"Read requests per minute\" and \"Write requests per minute\" (300 each by "
    "default). Every write also needs one read, so raise both. Then raise the limits "
    "of RelayPort in services/integrations/google/request_limits.py: it does not read "
    "Google's quota.\n"
)

_TOTAL_DESCRIPTIONS: dict[DeploymentTotal, tuple[str, str]] = {
    "writes": (
        f"[relayport] Google Sheets: all {MAX_WRITES} writes of a minute were used",
        f"RelayPort sent {MAX_WRITES} writes to Google Sheets within a minute, the most "
        "it allows itself for all users together. More trades were ready: they wait and "
        "are written later. A notifier that keeps no unsent trades can lose some.\n",
    ),
    "other_reads": (
        f"[relayport] Google Sheets: all {MAX_OTHER_READS} other reads of a minute were used",
        f"RelayPort sent {MAX_OTHER_READS} reads to Google Sheets within a minute that no "
        "write came with, the most it allows itself for all users together. They come "
        "from the form of the Google Sheet notifier, mostly. A user was asked to try "
        "again in a minute. No trade waits because of this.\n",
    ),
}


class TotalReachedEmails:
    """At most one email per total and day."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last_email_at: dict[DeploymentTotal, float] = {}

    def tell_host(self, total: DeploymentTotal) -> None:
        """Email the host that *total* was reached, unless told within a day. Never raises."""
        now = self._clock()
        with self._lock:
            last_email_at = self._last_email_at.get(total)
            if last_email_at is not None and now - last_email_at < _TOTAL_EMAIL_INTERVAL_S:
                return
            # Before the email, which takes time: another thread must not send it too.
            self._last_email_at[total] = now
        subject, description = _TOTAL_DESCRIPTIONS[total]
        result = alert_host(
            subject=subject,
            body=(
                f"{description}\n{_ASK_GOOGLE}\n"
                "This email is sent at most once a day.\n"
            ),
            key=f"google-total-reached:{total}",
        )
        if result == "failed":
            with self._lock:
                self._last_email_at.pop(total, None)


def tell_host_google_refused_requests() -> None:
    """Email the host that Google answered "too many requests". Never raises.

    One text for every request that met it, of a trade or of the console, to
    the Sheets API or to the Drive API: the cooldown of the alerts keeps it to
    one email an hour by default, whichever request was the first.
    """
    alert_host(
        subject="[relayport] Google refuses requests: too many in a minute",
        body=(
            "The Google Sheets API or the Google Drive API answered that RelayPort sent "
            "too many requests. RelayPort stays below the limits it knows for the Sheets "
            "API, and does not count its requests to the Drive API. A trade in the trade "
            "queue whose write was stopped this way waits a minute and is tried again; "
            "one that was sent without the queue can be lost. A user of the web console "
            "who met the refusal was told so. A quota of this project may be lower than "
            "Google's default, another program may use the same project, or RelayPort "
            "was just restarted.\n"
            "\n"
            "To allow more, ask Google for a larger quota: in the Google Cloud console of "
            "the project, open \"Quotas & System Limits\" and look at the Google Sheets "
            "API and at the Google Drive API. For the Sheets API, the quotas are \"Read "
            "requests per minute\" and \"Write requests per minute\" (300 each by "
            "default). Every write also needs one read, so raise both. Then raise the "
            "limits of RelayPort in services/integrations/google/request_limits.py: it "
            "does not read Google's quota, and has no limit for the Drive API.\n"
        ),
        key="google-too-many-requests",
    )
