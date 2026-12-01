"""Axiom's optional components: in his full build, left out of a build without them. Only the
component's own absence reads as "not here"; any other import error is raised."""

import importlib
import logging
from types import ModuleType

log = logging.getLogger("axiom.components")


def optional(module: str) -> ModuleType | None:
    """The module, or None when it (or the package it lives in) isn't installed."""
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as error:
        missing = error.name or ""
        if missing and (module == missing or module.startswith(missing + ".")):
            log.info(f"{module} is not installed: running without it")
            return None
        raise
