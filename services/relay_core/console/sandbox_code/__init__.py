"""Sandbox code — what a user needs to write code for the user code sandbox.

    preview_trades  — the trades a preview runs the code on: which, and in what order
    sample_trades   — the invented ones
    preview         — one run of the code on them, and what it gives
    routes          — the /sandbox-code endpoints

The code and everything it returns are hostile input. It runs in the
container only (``services/user_code_sandbox``), which
``relay_core.user_code_sandbox`` calls. The latest trades are in
``relay_core.deliveries.latest_trades``.
"""
