---
applyTo: "services/integrations/**"
---

# `services/integrations/` — External services other than brokers

One package per service. An integration imports `relay_core`; the core never imports an integration, except `relay_core/main.py`, which builds them. The only contract is `build_<name>_integration() -> Integration` (`relay_core/integration.py`), in the package's `integration.py`.

- **Endpoints belong under `CONSOLE_API_PREFIX`**: the session is checked only there. Build them with the helpers of `relay_core.console` (`json_errors`, `parse_model`, `get_signed_in_owner_id`), and put them in a `console/` package of the integration.
- **Every endpoint needs a two-user case** in the integration's `test_isolation.py` (`RoutesTriedWithTwoUsers`), and nothing in its `console/` package may import an `all_owners` module.
- **A background job runs forever and must not raise.** Look for the rows of every owner through `all_owners.py`, then handle each one for its own owner.
- **What it stores goes in the core**: a table module in `relay_core/console_db/` with an owner-bound store, and its API models in `relay_core/console/models.py`. The rules of ownership and encryption are in the `relay_core` instructions.
- **Checks:** the directory is in the `lint` and `typecheck` targets, in pytest's `testpaths`, in the relays image (`Dockerfile`, `.dockerignore`) and in the mounts of the local and E2E stacks. A new package inside it needs none of that again; its `build_…` call goes in `relay_core/main.py`.

## Google (`google/`)

A user connects a Google account by signing in at Google and picking a spreadsheet there (scope `drive.file`: the picked files only). The code that adds rows to a sheet is there, and no notifier uses it yet. Decisions: `docs/console-plan.md` ("Chosen for the Google Sheet notifier").

- **Modules.** `settings.py` (the OAuth client), `http_client.py` (every request to Google), `oauth.py` (the sign-in address, codes, tokens, revocation), `drive.py` (which account, the file check), `sheets.py` (the tabs, the tab check, adding rows), `connections.py` (`GoogleConnections`, the rules of a connected account), `account_locks.py`, `weekly_refresh.py`, `errors.py`, `integration.py`. In `console/`: `routes.py` (`/google/...`), `settings.py` (`GoogleSignInSettings`: the client and the return address), `pending_sign_ins.py` (the `state` and the PKCE verifier of each sign-in under way), `error_mapping.py` (a failure of Google → an `ApiError`).
- **`google/__init__.py` and `google/console/__init__.py` import nothing**: the CLI imports `google.console.settings` and must not load the rest.
- **One `GoogleConnections` per process**, made by `build_google_integration()` for the endpoints and the weekly refresh. Its locks and access tokens only work when they are shared: never build a second one.
- **Everything that changes a grant holds the lock of the Google account, not of the connection**: refresh, storing a sign-in, disconnect. Two users can connect the same Google account, and Google treats their tokens as one grant.
- **Revoke only when the last connection of the Google account is gone.** A revocation ends every token this deployment holds for that account, those of other users included. For the same reason never revoke a token that was replaced, or the one of a sign-in that is refused: drop it. A sign-in that began before a revocation ended is refused.
- **`disconnect()` is the only way to delete a connection.** Deleting a user must call it for each of their connections before the user's row goes; a plain `DELETE` would leave the access at Google.
- **A connection ends only on `invalid_grant`, and only if the stored token is still the refused one.** A 5xx, a timeout, a quota or an answer that cannot be read is `GoogleUnavailableError`: temporary. A refused client or project is `GoogleClientRefusedError`: the host gets an email, the user is asked nothing.
- **What comes from the browser is not trusted.** The `state` must be known, unused, younger than 10 minutes and from the same user and session; all four failures get one answer. The granted scope is checked, because a user can untick it. The file id is checked with that user's token: a spreadsheet, not in the bin, that they can edit. Google accepts rows for a file in the bin, so only this check refuses one.
- **An account is recognised by Google's `permissionId`, never by its email address**, which can change hands. Reconnecting refuses another account.
- **The PKCE verifier stays on the relay**, next to the `state`. Do not send it to the browser: it is what makes a stolen code worthless.
- **A new request to Google goes through `send_to_google()`**, which has a deadline for the whole exchange, a limit on the size of the answer and no redirects. Read the answer with a `GoogleModel`.
- **Text goes to a sheet as a `stringValue`, never a `formulaValue`**, whatever it looks like: it comes from a broker or a user's code. The test of each kind of cell is in `test_sheets.py`.
- **`append_rows()` is one request and is never repeated by the function.** Google applies it whole or not at all, and cannot recognise one it was sent before. Without rows it sends nothing: the token and the tab are not checked. So the error says how far the request got: `GoogleNotReachedError` (nothing was sent), `GoogleNoAnswerError` (the rows may be there; a 502, 503 or 504 to the write counts as this, because a server in front of the one that adds rows can send them after the write), any other (Google answered, no row was added; a 500 is one of these). A 2xx whose body breaks off is a success. Keep these apart in every new error: a wrong one loses rows or writes them twice.
- **A 400 to a write (`RowsRefusedError`) does not say whether the tab is gone or protected**: only Google's text does, which is not read. `check_tab()` tells, with one more request.
- **Never log or raise Google's own message, a code, a token, a file id, a file name or an email address.** An error holds the HTTP status and a reason from the known list. Logs name a connection by its id. An email address goes to its owner only, and every answer of these routes is `no-store`.
- **Calls to Google on a request run in a `CallQueue`** (`relay_core/console/call_queue.py`; 4 at once, 8 waiting, 3 per user, then `429`), not in the default thread pool, which the engines use. Its thread gives the place back, not the request: a request that is cancelled leaves the call running. Everything in `connections.py` blocks: call it from a worker thread.
- **No answer may tell a user that somebody else connected the same Google account.** That is why a disconnect answers as soon as the row is deleted, before Google is asked: the wait would tell.
- **`CONSOLE_PUBLIC_URL` and `RETURN_PATH` make the return address.** It is registered at Google: a change of the path breaks every deployment's sign-in.
- **Tests** use `FakeGoogle` (`test_support.py`), which keeps grants, tokens and files like the real one: use it instead of mocking `connections.py`. It must refuse what the real one refuses: a write with a field it does not know, a cell of an unknown kind, a tab that is gone or protected. `scripts/google_sign_in_check.py` asks the real Google, by hand; what it found is in the plan.
