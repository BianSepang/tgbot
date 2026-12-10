"""Protocol and result types for direct-link generators.

A direct-link generator turns a user-facing page/share URL into a URL that
aria2c can download directly (possibly with extra request headers). Each
supported host gets one module in this package implementing
:class:`DirectLinkGenerator`; matching is by the module's compiled regex.
"""

import re
from typing import Protocol, TypedDict


class DirectLinkError(RuntimeError):
    """Raised by a generator when it cannot produce a direct link."""


class ResolvedLink(TypedDict):
    """Outcome of resolving a user-supplied URL to a downloadable URL.

    Attributes:
        direct_url: URL handed to aria2c. Equals the original URL when no
            generator matched or generation fell back.
        filename: Suggested output filename (basename only), or ``None``
            when the generator did not derive one.
        headers: Extra HTTP headers aria2c must send, or ``None``.
        source_url: Original user-supplied URL.
        generator: Name of the generator that produced ``direct_url``,
            or ``None`` when falling back to the original URL.
    """

    direct_url: str
    filename: str | None
    headers: dict[str, str] | None
    source_url: str
    generator: str | None


class DirectLinkGenerator(Protocol):
    """Contract every generator module must satisfy.

    Attributes:
        name: Short human-readable generator name shown to users.
        pattern: Regex matched (``search``) against the candidate URL.
            Modules should anchor it (``^https?://...``) so hosts cannot
            be spoofed by lookalike suffixes.
    """

    name: str
    pattern: re.Pattern[str]

    async def generate(self, url: str) -> ResolvedLink:
        """Resolves ``url`` to a direct download URL.

        Args:
            url: Original user-supplied page/share URL (already validated
                by the caller with ``validate_url``).

        Returns:
            Populated :class:`ResolvedLink` with ``generator`` set to
            this generator's ``name``.

        Raises:
            DirectLinkError: When no direct link can be produced. The
                resolver treats any exception as a fallback signal, so
                generators should prefer this type for expected failures.
        """
        ...
