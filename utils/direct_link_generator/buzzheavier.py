"""Direct-link generator for BuzzHeavier landing-page URLs.

How it works (verified against the live site):

1. Load the landing page with ``curl_cffi`` impersonating Chrome. Plain
   HTTP clients get a Cloudflare 403 challenge there — the difference is
   the browser-like TLS/HTTP fingerprint, not JS execution (no cookies
   are set), so no browser is needed.
2. Read the primary download button's ``hx-get`` attribute, e.g.
   ``/<id>/download?t=<expiry-ms-base64>.<signature>``.
3. Replicate the site's own ``copyDownloadLink()`` fetch exactly:
   ``GET <hx-get>`` with ``HX-Request: true`` returns HTTP 204 with an
   ``HX-Redirect`` header holding the real direct link
   (``https://ts.buzzheavier.com/d/<id>?v=<signed-token>``). That link
   works standalone (no cookies/UA/Referer) and supports HTTP Range.

Deliberately preserved constraints from the standalone tool this was
converted from:

- Exactly ONE ``/download`` request is made — a second one immediately
  after (e.g. the ``&alt=true`` mirror) gets a Cloudflare 403.
- The Download button is never "clicked" (ad code intercepts clicks);
  the ``hx-get`` path is fetched directly like the site's own JS does.
- The Playwright fallback engine and ``--mirror``/``--verify`` options
  are not ported: a headless browser is heavyweight/fragile in bot
  deployments and headed mode is impossible there. When Cloudflare
  blocks the curl engine, this generator raises ``DirectLinkError`` and
  the resolver falls back to the original URL.
"""

import html as html_lib
import logging
import re
from urllib.parse import urljoin, urlparse

from utils.direct_link_generator.base import DirectLinkError, ResolvedLink

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT_SECONDS: float = 8.0
_MAX_LANDING_BYTES: int = 1_000_000

_ALLOWED_HOSTS: frozenset[str] = frozenset({"buzzheavier.com", "www.buzzheavier.com"})
_FILE_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]{6,40}$")
_HX_GET_RE: re.Pattern[str] = re.compile(r'hx-get="([^"]+/download\?[^"]*)"')


def _normalise_url(url: str) -> tuple[str, str]:
    """Validates a BuzzHeavier URL; returns (normalised_url, file_id)."""
    parsed = urlparse(url.strip())
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or hostname not in _ALLOWED_HOSTS:
        raise DirectLinkError(f"not a buzzheavier URL: {url!r}")
    segments = [s for s in parsed.path.split("/") if s]
    if not segments or not _FILE_ID_RE.match(segments[0]):
        raise DirectLinkError(f"no valid buzzheavier file id in URL: {url!r}")
    file_id = segments[0]  # also handles pasted /<id>/download?t=... links
    normalised = parsed._replace(  # stdlib namedtuple rebuild
        scheme="https", netloc="buzzheavier.com", path=f"/{file_id}",
        params="", query="", fragment="",
    ).geturl()
    return normalised, file_id


def _parse_landing_html(html: str) -> tuple[str | None, str | None]:
    """Extracts (filename, primary download path) from landing HTML."""
    paths = [p.replace("&amp;", "&") for p in _HX_GET_RE.findall(html)]
    primary = next((p for p in paths if "alt=true" not in p), None)

    filename: str | None = None
    name_match = re.search(r'class="file-name"[^>]*>(.*?)</p>', html, flags=re.DOTALL)
    if name_match is None:
        name_match = re.search(r"<title>(.*?)</title>", html, flags=re.DOTALL)
    if name_match is not None:
        text = html_lib.unescape(re.sub(r"<[^>]+>", "", name_match.group(1))).strip()
        filename = text or None
    return filename, primary


def _validate_direct(direct: str) -> str:
    """Ensures the HX-Redirect target really is a BuzzHeavier file URL."""
    parsed = urlparse(direct)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith("buzzheavier.com"):
        raise DirectLinkError(f"unexpected HX-Redirect target: {direct[:200]!r}")
    return direct


class BuzzHeavierGenerator:
    """Resolves buzzheavier.com landing URLs via the hx-get signed path."""

    name = "buzzheavier"
    pattern: re.Pattern[str] = re.compile(
        r"^https?://(?:www\.)?buzzheavier\.com/[A-Za-z0-9_-]{6,40}"
        r"(?:/download)?/?(?:[?#].*)?$"
    )

    async def generate(self, url: str) -> ResolvedLink:
        """Loads the landing page and exchanges its signed path for a direct link.

        Args:
            url: BuzzHeavier landing URL (already matched by ``pattern``).

        Returns:
            Resolved link with the HX-Redirect direct URL and the page's
            filename when present.

        Raises:
            DirectLinkError: On Cloudflare blocks, missing download path,
                missing HX-Redirect header, or unexpected redirect target.
        """
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError as exc:
            raise DirectLinkError("curl_cffi is not installed") from exc

        normalised, _file_id = _normalise_url(url)
        async with AsyncSession(impersonate="chrome") as session:
            landing = await session.get(normalised, timeout=_REQUEST_TIMEOUT_SECONDS)
            logger.debug("buzzheavier landing -> HTTP %s", landing.status_code)
            if landing.status_code != 200:
                raise DirectLinkError(
                    f"landing page returned HTTP {landing.status_code} "
                    "(Cloudflare challenge not passed)"
                )
            html = landing.text[:_MAX_LANDING_BYTES]
            filename, download_path = _parse_landing_html(html)
            if not download_path:
                raise DirectLinkError(
                    "no hx-get download path on landing page; "
                    "buzzheavier markup may have changed"
                )
            download_url = urljoin(normalised, download_path)

            # Exactly ONE /download request, mirroring copyDownloadLink().
            step = await session.get(
                download_url,
                headers={"HX-Request": "true"},
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
            logger.debug("buzzheavier /download -> HTTP %s", step.status_code)
            direct = step.headers.get("hx-redirect")
            if not direct:
                raise DirectLinkError(
                    f"no HX-Redirect header from /download (HTTP {step.status_code})"
                )

        return ResolvedLink(
            direct_url=_validate_direct(direct),
            filename=filename,
            headers=None,
            source_url=url,
            generator=self.name,
        )
