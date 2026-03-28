"""Pyrogram command and callback handler plugins."""

import importlib
import logging
import pkgutil

logger = logging.getLogger(__name__)


def load_plugins() -> None:
    """Discovers and imports all plugin modules in this package.

    Iterates over every module in the ``plugins`` package directory using
    ``pkgutil.iter_modules``, skipping any whose name begins with ``_``.
    Each valid module is imported with ``importlib.import_module`` so its
    module-level ``@command`` and ``@on_callback_query`` decorators fire and
    queue their handlers in ``core.handler._pending_handlers``.

    If a module raises an exception during import it is skipped and a warning
    is logged with the full traceback; remaining plugins continue to load.

    Returns:
        None
    """
    package_path = __path__
    package_name = __name__

    for module_info in pkgutil.iter_modules(package_path):
        name = module_info.name
        if name.startswith("_"):
            continue
        full_name = f"{package_name}.{name}"
        try:
            importlib.import_module(full_name)
            logger.debug("Loaded plugin: %s", full_name)
        except Exception:
            logger.warning("Failed to load plugin %s", full_name, exc_info=True)
