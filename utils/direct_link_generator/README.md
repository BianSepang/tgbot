# Writing a direct-link generator

A **direct-link generator** turns a user-facing page/share URL (the kind a
person pastes into `/download` or URL-mode `/upload`) into a URL that
aria2c can download directly. This folder is the registry + resolver;
your site support is one new module here.

Flow, once yours is registered:

```
user link ──► match_generator() ──► your generate() ──► direct URL ──► aria2c
                   │ no match / you raise / timeout
                   └──────────────► original link (fallback, unchanged)
```

## Quick start

1. Create `utils/direct_link_generator/<site>.py` (see skeleton below).
2. Register it in `__init__.py`:

   ```python
   from utils.direct_link_generator import register_generator
   from utils.direct_link_generator.<site> import <Site>Generator

   register_generator(<Site>Generator())
   ```

3. Add tests (see [Testing](#testing)) and run the full checks.

## Module skeleton

```python
"""Direct-link generator for <site> page URLs."""

import logging
import re

import aiohttp

from utils.direct_link_generator.base import DirectLinkError, ResolvedLink

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS: float = 20.0


class ExampleGenerator:
    """Resolves <site> page URLs to direct file URLs."""

    name = "example"  # shown to users in notifications/panel
    pattern: re.Pattern[str] = re.compile(
        r"^https?://(?:www\.)?example\.com/(?:file|download)/[A-Za-z0-9_-]+/?$"
    )

    async def generate(self, url: str) -> ResolvedLink:
        """Fetches the page at ``url`` and extracts the direct file URL."""
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS)
        ) as session, session.get(url) as resp:
            resp.raise_for_status()
            # Bound the read: page HTML is small, never stream unbounded.
            html = (await resp.content.read(1_000_000)).decode(
                errors="replace"
            )

        match = re.search(r'href="(https://[^"]+\.[A-Za-z0-9]{1,5})"', html)
        if match is None:
            raise DirectLinkError("no direct link found on page")

        return ResolvedLink(
            direct_url=match.group(1),
            filename=None,  # or a name you derived from the page
            headers=None,  # or {"Referer": url} if the host requires it
            source_url=url,
            generator=self.name,
        )
```

`generate()` may also be a plain async function + a small data holder if
that fits better — what matters is the object you register exposes `name`,
`pattern`, and `async generate(url)`.

## Contract rules

- **`pattern` must be anchored** (`^https?://...`). Matching uses
  `pattern.search()`, and the first registered generator that matches
  wins — a loose pattern can shadow later generators or be spoofed by
  lookalike hosts (`evil-example.com`).
- **Input is pre-validated**: callers run `validate_url()` before matching
  (public http/https only, literal private/loopback IPs rejected). You
  receive that URL unchanged — don't re-validate it, just fetch it.
- **Output is re-validated for you**: if your `direct_url` fails
  `validate_url()` (e.g. it points at a private IP), the resolver discards
  it and falls back to the original URL. Redirects to `file://`, `ftp://`,
  or internal addresses will never reach aria2c.
- **Raise `DirectLinkError` for expected failures** (page structure
  changed, file deleted, expired share…). Any exception — including
  timeouts — triggers the same logged fallback to the original URL, so
  raising is always safe; the bot never breaks because of your module.
- **Mind the clock**: the resolver kills `generate()` after 20 seconds
  (`_RESOLVE_TIMEOUT_SECONDS` in `__init__.py`). Keep fetches to one or
  two requests; don't poll, download, or retry in loops.
- **Bound every read** (`resp.content.read(N)`), exactly like
  `utils/torrent_utils.download_torrent_file` does — a hostile or broken
  page must not exhaust memory.
- **`filename`** is reduced to a bare basename by the resolver (path
  separators are stripped), so return the page's display name freely;
  return `None` to let aria2c derive it from the direct URL.
- **`headers`** are forwarded verbatim to aria2c (`Referer`, `User-Agent`,
  `Cookie`…). Use them when the file host checks them; omit otherwise.
- **Logging**: the resolver logs `generated direct link: <url> -> <direct>`
  under your module's logger name (`utils.direct_link_generator.<site>`)
  automatically. Add your own `logger.info/debug` lines for fetch steps
  if useful — do not log credentials or full cookie values.

## What users see

When your pattern matches, both commands announce it before resolving:

- `/download`: a reply `🔗 Direct link detected via \`<name>\` — generating…`,
  edited to `✅ Direct link generated — downloading…` (or a ⚠️ fallback
  notice if resolution fails).
- `/upload` URL mode: the shared panel entry switches to `processing`
  under your generator's `name`, then to `downloading`.

So `name` should be short and recognizable (e.g. `mediafire`, not
`MediaFireGenerator2000`).

## Testing

Add cases to `tests/test_direct_link_generator.py` (fake generators there
show the pattern). At minimum:

1. `match_generator(page_url)` returns your generator; near-miss URLs
   (wrong host, lookalike suffix, non-page path) do **not** match.
2. With a fake HTTP layer (monkeypatch `aiohttp.ClientSession`, or factor
   the HTML→link extraction into a pure helper and test that), assert
   `generate()` returns the expected `ResolvedLink`.
3. Failure page/errors → `DirectLinkError` (resolver fallback is already
   covered by the shared tests).

Integration is already covered generically: once registered, both
commands use your module with no further wiring.

## Checklist

- [ ] `utils/direct_link_generator/<site>.py` created (skeleton above)
- [ ] Anchored `pattern`, short `name`
- [ ] Bounded reads + explicit timeouts; `DirectLinkError` on failure
- [ ] Registered in `__init__.py` via `register_generator(...)`
- [ ] Tests added; `uv run pytest -q`, `uv run ruff check .`,
      `uv run pyright` all pass
- [ ] `README.md` (repo root) / `AGENTS.md` mention updated if the new
      host is user-visible behaviour worth documenting
