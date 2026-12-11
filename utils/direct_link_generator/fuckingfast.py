"""Direct-link generator for FuckingFast landing-page URLs.

How it works (verified against the live site):

1. GET the landing page with ``curl_cffi`` impersonating Chrome. Plain
   HTTP clients get a Cloudflare 403 challenge there — the difference
   is the browser-like TLS/HTTP fingerprint, not JS execution (no
   cookies are set), so no browser is needed.
2. Read the DOWNLOAD button's ``hx-post`` attribute, e.g.
   ``/f/<id>/go``. (The URL fragment, e.g. ``#Some_File.part01.rar``,
   is just a filename hint — it is never sent to the server.)
3. POST to that path with header ``HX-Request: true`` and an empty form
   body — exactly what the site's htmx button sends. The server replies
   200 with an ``HX-Redirect`` header holding the real direct link
   (``https://dl.fuckingfast.co/dl/<signed-token>``), which works
   standalone (no cookies/UA/Referer) and supports HTTP Range.

Constraints preserved from the standalone tool this was converted from:

- Exactly ONE ``/go`` POST is made.
- The DOWNLOAD button is never "clicked" — it is wrapped in an ad
  interceptor; the ``hx-post`` path is invoked like the site's own JS.
- When Cloudflare blocks the curl engine this generator raises
  ``DirectLinkError`` and the resolver falls back to the original URL.
"""

import html as html_lib
import logging
import re
from urllib.parse import unquote, urljoin, urlparse

from utils.direct_link_generator.base import DirectLinkError, ResolvedLink

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT_SECONDS: float = 8.0
_MAX_LANDING_BYTES: int = 1_000_000

_ALLOWED_HOSTS: frozenset[str] = frozenset({"fuckingfast.co", "www.fuckingfast.co"})
_FILE_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]{6,40}$")
_HX_POST_RE: re.Pattern[str] = re.compile(r'hx-post="([^"]+)"')


def _normalise_url(url: str) -> tuple[str, str, str | None]:
    """Validates a FuckingFast URL.

    Returns:
        Tuple of (normalised landing URL without fragment, file id,
        fragment filename hint or ``None``). Handles landing URLs
        (``/<id>#name.ext``) and pasted ``/f/<id>/go`` links alike: the
        file id is the first path segment that is not ``f``.
    """
    parsed = urlparse(url.strip())
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or hostname not in _ALLOWED_HOSTS:
        raise DirectLinkError(f"not a fuckingfast URL: {url!r}")
    segments = [s for s in parsed.path.split("/") if s]
    if segments and segments[0] == "f":
        segments = segments[1:]
    if not segments or not _FILE_ID_RE.match(segments[0]):
        raise DirectLinkError(f"no valid fuckingfast file id in URL: {url!r}")
    file_id = segments[0]
    normalised = parsed._replace(  # stdlib namedtuple rebuild
        scheme="https", netloc="fuckingfast.co", path=f"/{file_id}",
        params="", query="", fragment="",
    ).geturl()
    fragment_name = unquote(parsed.fragment) if parsed.fragment else None
    return normalised, file_id, fragment_name


def _parse_landing_html(html: str) -> tuple[str | None, str | None]:
    """Extracts (filename, go path) from landing HTML."""
    posts = [p.replace("&amp;", "&") for p in _HX_POST_RE.findall(html)]
    go_path = next((p for p in posts if p.rstrip("/").endswith("/go")), None)

    filename: str | None = None
    name_match = re.search(r'class="text-xl"[^>]*>(.*?)</span>', html, flags=re.DOTALL)
    if name_match is None:
        name_match = re.search(r"<title>(.*?)</title>", html, flags=re.DOTALL)
    if name_match is not None:
        text = html_lib.unescape(re.sub(r"<[^>]+>", "", name_match.group(1))).strip()
        filename = text or None
    return filename, go_path


def _validate_direct(direct: str) -> str:
    """Ensures the HX-Redirect target really is a FuckingFast file URL."""
    parsed = urlparse(direct)
    if (
        parsed.scheme != "https"
        or not (parsed.hostname or "").endswith("fuckingfast.co")
        or not parsed.path.startswith("/dl/")
    ):
        raise DirectLinkError(f"unexpected HX-Redirect target: {direct[:200]!r}")
    return direct


class FuckingFastGenerator:
    """Resolves fuckingfast.co landing URLs via the hx-post /go path."""

    name = "fuckingfast"
    pattern: re.Pattern[str] = re.compile(
        r"^https?://(?:www\.)?fuckingfast\.co/(?:f/)?[A-Za-z0-9_-]{6,40}"
        r"(?:/go)?/?(?:[?#].*)?$"
    )

    async def generate(self, url: str) -> ResolvedLink:
        """Loads the landing page and exchanges its /go path for a direct link.

        Args:
            url: FuckingFast landing URL (already matched by ``pattern``).
                A ``#filename`` fragment is used as a filename hint when
                the page itself does not name the file.

        Returns:
            Resolved link with the HX-Redirect direct URL.

        Raises:
            DirectLinkError: On Cloudflare blocks, missing /go path,
                missing HX-Redirect header, or unexpected redirect target.
        """
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError as exc:
            raise DirectLinkError("curl_cffi is not installed") from exc

        normalised, _file_id, fragment_name = _normalise_url(url)
        async with AsyncSession(impersonate="chrome") as session:
            landing = await session.get(normalised, timeout=_REQUEST_TIMEOUT_SECONDS)
            logger.debug("fuckingfast landing -> HTTP %s", landing.status_code)
            if landing.status_code != 200:
                raise DirectLinkError(
                    f"landing page returned HTTP {landing.status_code} "
                    "(Cloudflare challenge not passed)"
                )
            html = landing.text[:_MAX_LANDING_BYTES]
            filename, go_path = _parse_landing_html(html)
            if not go_path:
                raise DirectLinkError(
                    "no hx-post '/go' path on landing page; "
                    "fuckingfast markup may have changed"
                )
            go_url = urljoin(normalised, go_path)

            # Exactly ONE POST, replicating the site's htmx button:
            # empty form body + HX-Request header -> HX-Redirect header.
            step = await session.post(
                go_url,
                headers={"HX-Request": "true"},
                data="",
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
            logger.debug("fuckingfast /go -> HTTP %s", step.status_code)
            direct = step.headers.get("hx-redirect")
            if not direct:
                raise DirectLinkError(
                    f"no HX-Redirect header from /go (HTTP {step.status_code})"
                )

        return ResolvedLink(
            direct_url=_validate_direct(direct),
            filename=filename or fragment_name,
            headers=None,
            source_url=url,
            generator=self.name,
        )
