"""The console db — the SQLite file holding what is set up through the web console.

Users with their sessions, and the notifiers. Relays join them in phase 5
of ``docs/console-plan.md``. Written by the console API, read by the engines:
the registry and the delivery retry worker load notifiers from it.

Exists only with ``WEB_CONSOLE_ENABLED`` on. With the flag off nothing here
runs and no file is created.

Modules:
    settings    — env getter: the file's path (``CONSOLE_DB_PATH``)
    connection  — opens the file, creates every table, holds its schema
                  version and says which tables are owned
    users       — SQL of the users table, and the ``UserId`` type
    sessions    — SQL of the sessions table
    notifiers   — SQL of the notifiers table (``OwnedNotifiers``), and the
                  env-import marker
    all_owners  — changes the encryption key of every owner's notifiers, at startup

What belongs to a user (today the notifiers) is reached only through a
store object bound to that user's ``OwnerId`` (see ``relay_core.owner_id``).

Every SQL statement on this file is in this package, one module per table.
The rules that decide what is written (who may sign in, what a notifier
applies to) are with their feature: ``relay_core.console.auth``,
``relay_core.notifier``.
"""
