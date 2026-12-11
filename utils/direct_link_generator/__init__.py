"""Regex-matched direct-link resolution shared by /download and /upload.

Flow: ``link -> matching generator (if any) -> direct URL -> aria2c``.
When no generator matches — or generation fails/times out/yields an unsafe
URL — the original link is used unchanged, so behaviour without any
registered generators is identical to feeding the URL straight to aria2c.

To support a new host: create ``utils/direct_link_generator/<site>.py``
defining a ``DirectLinkGenerator``, then import it here and call
:func:`register_generator` with an instance.
"""

import asyncio
import logging
import os

from utils.direct_link_generator.base import (
    DirectLinkError,
    DirectLinkGenerator,
    ResolvedLink,
)
from utils.direct_link_generator.buzzheavier import BuzzHeavierGenerator
from utils.direct_link_generator.fuckingfast import FuckingFastGenerator
from utils.ytdl_utils import validate_url

__all__ = [
    "GENERATORS",
    "DirectLinkError",
    "DirectLinkGenerator",
    "ResolvedLink",
    "match_generator",
    "register_generator",
    "resolve_direct_link",
]

logger = logging.getLogger(__name__)

_RESOLVE_TIMEOUT_SECONDS: float = 20.0

# Ordered registry; the first generator whose pattern matches wins.
GENERATORS: list[DirectLinkGenerator] = []


def register_generator(generator: DirectLinkGenerator) -> DirectLinkGenerator:
    """Adds ``generator`` to the end of the matching registry.

    Args:
        generator: Generator instance to register.

    Returns:
        The registered generator (allows decorator-style use).
    """
    GENERATORS.append(generator)
    return generator


def match_generator(url: str) -> DirectLinkGenerator | None:
    """Returns the first registered generator whose pattern matches ``url``.

    Args:
        url: Candidate user-supplied URL.

    Returns:
        Matching generator, or ``None`` when no generator claims the URL.
    """
    for generator in GENERATORS:
        if generator.pattern.search(url):
            return generator
    return None


def _fallback_link(url: str) -> ResolvedLink:
    """Builds the unchanged-URL result used when no generator applies."""
    return ResolvedLink(
        direct_url=url,
        filename=None,
        headers=None,
        source_url=url,
        generator=None,
    )


def _sanitize_filename(filename: str | None) -> str | None:
    """Reduces a generator-supplied filename to a bare basename."""
    if not filename:
        return None
    basename = os.path.basename(filename.replace("\\", "/"))
    return basename or None


async def resolve_direct_link(
    url: str,
    *,
    generator: DirectLinkGenerator | None = None,
) -> ResolvedLink:
    """Resolves ``url`` through its matching generator, with fallback.

    The caller may pre-match via :func:`match_generator` (e.g. to notify
    the user) and pass the result in; otherwise matching happens here.
    Any generator failure, timeout, or unsafe output URL falls back to
    the original ``url`` — resolution never raises for generator errors.

    Args:
        url: Original user-supplied URL (callers validate it first).
        generator: Pre-matched generator, or ``None`` to match here.

    Returns:
        Resolved link; ``direct_url`` equals ``url`` on fallback.
    """
    matched = generator if generator is not None else match_generator(url)
    if matched is None:
        return _fallback_link(url)

    try:
        resolved = await asyncio.wait_for(
            matched.generate(url), timeout=_RESOLVE_TIMEOUT_SECONDS
        )
    except Exception:
        logger.warning(
            "Direct link generator %s failed for %s; falling back to original URL",
            matched.name,
            url,
            exc_info=True,
        )
        return _fallback_link(url)

    direct_url = resolved.get("direct_url", "")
    if not validate_url(direct_url):
        logger.warning(
            "Direct link generator %s produced unsafe URL for %s; "
            "falling back to original URL",
            matched.name,
            url,
        )
        return _fallback_link(url)

    # Log under the generator module's own logger name
    # (utils.direct_link_generator.<site>) so the producing module is
    # visible in log output.
    logging.getLogger(type(matched).__module__).info(
        "generated direct link: %s -> %s", url, direct_url
    )
    return ResolvedLink(
        direct_url=direct_url,
        filename=_sanitize_filename(resolved.get("filename")),
        headers=resolved.get("headers"),
        source_url=url,
        generator=matched.name,
    )


# Built-in generators, in registration (matching-priority) order.
register_generator(BuzzHeavierGenerator())
register_generator(FuckingFastGenerator())
