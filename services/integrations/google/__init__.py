"""Google accounts — signing in, keeping access, and reading spreadsheets.

The endpoints of the web console are in ``console/``. The rest also serves code
that runs without a request, such as the weekly refresh.

The CLI imports a settings module from here, so this module imports nothing.

Modules:
    settings       — env getter of the deployment's Google OAuth client
    errors         — what can go wrong, by what can be done about it
    http_client    — one request to Google, with its limits
    oauth          — the sign-in address, tokens and their revocation
    drive          — which account signed in, and the check of a picked file
    sheets         — the sheets of a spreadsheet
    account_locks  — one operation at a time on a Google account
    connections    — the rules: connect, refresh, disconnect
    weekly_refresh — keeps quiet connections alive
    integration    — builds what the relay process runs

A Google account a user connected is a row of ``google_connections``
(``relay_core/console_db/google_connections.py``).
"""
