"""Google accounts in the web console: the ``/google`` endpoints.

    settings          — what sign-in needs: the client and the return address
    pending_sign_ins  — the ``state`` and verifier of the sign-ins under way
    call_queue        — bounds the calls to Google that run at once
    error_mapping     — what each failure answers
    routes            — the endpoints

What a connected account is, and how Google is called, is in
``integrations.google``. ``settings`` is imported by the CLI, so this module
imports nothing.
"""
