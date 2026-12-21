"""Pytest configuration for the CLI's unit tests."""

# `test_webhook.py` is the `test-webhook` command (it sends sample trades to the
# configured webhook endpoint), not a test module: keep pytest from importing it.
collect_ignore = ["test_webhook.py"]
