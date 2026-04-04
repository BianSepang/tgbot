"""Shared lifecycle signals for the bot process.

This module owns the ``restart_event`` flag that coordinates restart intent
between the admin command handlers (``plugins/admin.py``) and the process
supervisor in ``main.py``.

When ``restart_event`` is set before SIGTERM is delivered, ``main.py`` treats
the exit as a restart rather than a clean shutdown and calls
``_restart_process()`` to ``execve`` a fresh bot instance.

The event is intentionally a plain module-level object (no factory function)
so it mirrors the ``_conn`` pattern in ``utils/state_db.py`` and is trivially
importable by any module that needs to inspect or mutate restart state.
"""

import asyncio

restart_event: asyncio.Event = asyncio.Event()
