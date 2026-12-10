# Test suite

Hermetic `pytest` suite for the bot's logic that can break silently:
security guards, persistence, handler wiring, and rendering. It needs no
Telegram account, no network, no `aria2c`/`7z`/`ffmpeg`, and never touches
the real `bot_state.db` or your real `config.toml` values.

```bash
uv sync --group dev
uv run pytest -q        # 381 tests
uv run ruff check .
uv run pyright
```

## Why this bot needs one

This codebase previously had no automated tests — only lint and type
checks, which cannot catch behaviour regressions. Several areas are
all-or-nothing safety properties where a plausible refactor breaks things
quietly:

- **Access control** (`core/filters.py`, `utils/state_db.py`): a wrong
  comparison could open admin commands to every approved user, or lock the
  owner out. Protected commands (`/enable`, `/help`, …) must stay
  undisableable even if a stray DB row appears.
- **Path confinement** (`utils/path_utils.py`): `/upload`, `/zip`, cleanup
  all resolve user paths inside `download_dir`. A prefix-matching bug turns
  into arbitrary local file read/delete.
- **URL/format validation** (`utils/ytdl_utils.py`): private/loopback IP
  literals must stay rejected (SSRF guard), and callback format ids must
  stay inside the allow-list so crafted callback data cannot inject
  selectors — Telegram also caps callback data at 64 bytes.
- **Wiring** (`core/handler.py`, `plugins/*`): commands register help
  metadata and queue handlers by import side effect. Forgetting `plugin=`
  or renaming a command silently drops it from `/help` and enable/disable.
- **Destructive/archive flows** (`utils/archive_utils.py`,
  `utils/aria2_client.py`): overwrite-on-zip, temp-dir cleanup on failure,
  and `.aria2` sidecar removal must behave exactly as documented.
- **Restart/startup** (`main.py`): the `os.execve` restart cap and startup
  ordering are process-lifecycle logic that cannot be eyeballed after the
  fact.

## What is covered

| File | Protects |
|---|---|
| `test_config.py` | config float/path helpers; missing config exits `1` (subprocess) |
| `test_path_utils.py` | path confinement, `..`/sibling-prefix escapes, symlink-skipping walks, natural sort |
| `test_fileio.py` | async file I/O round-trips on `tmp_path` |
| `test_filters.py` | admins/approved users/approved chats policy; approved ≠ admin; `enabled_filter` |
| `test_state_db.py` | SQLite enable/disable, protected bypass, fail-open reads, one-shot restart message |
| `test_message.py` | `flags`/`args` token parsing; FloodWait retry-once, RPCError swallow |
| `test_handler_registry.py` | `@command` registration/queueing, `register_handlers` flush-once, Safe wrappers |
| `test_plugins_wiring.py` | every plugin loads; expected commands/aliases; protected-plugin shape; 28 handlers |
| `test_download_upload.py` | progress bars, size/duration formatting, panel text, cancellation, media naming/typing |
| `test_ytdl_utils.py` | URL SSRF guard, format-id allow-list, codec labels, session-owner checks, button dedup/cap |
| `test_torrent_utils.py` | magnet/torrent-URL detection |
| `test_direct_link_generator.py` | direct-link registry/resolver (fallback, SSRF re-validation, timeout, filename sanitize), `/download` notice+resolve flow, `/upload` processing+resolve flow |
| `test_control_helpers.py` | enable/disable target resolution, ambiguous keyboard, apply-helper replies |
| `test_archive_utils.py` | `7z` command shape, password errors, exit codes, progress parsing, unzip layout (fake subprocess) |
| `test_aria2_helpers.py` | aria2 status interpretation, filepath/dirpath rules, sidecar cleanup |
| `test_gdrive_helpers.py` | `/gdlist` text/keyboard rendering, credential classification |
| `test_ytdl_session.py` | session TTL eviction (missing/stale timestamps) |
| `test_media_utils.py` | graceful degradation when `ffmpeg`/`ffprobe` are absent |
| `test_main_lifecycle.py` | startup identity log, restart cap + `execve` handoff, startup order, shutdown isolation |

## What is deliberately not covered

Live Telegram delivery, the aria2 daemon/JSON-RPC transport, real yt-dlp
extraction/download, Google Drive network calls (token refresh, chunked
upload), and real `7z`/`ffmpeg` execution. Those need accounts, binaries,
and network; they are faked at the module boundary (monkeypatched
subprocess/DB/client) rather than integrated. Add integration tests only
behind an explicit opt-in marker so the default suite stays hermetic.

## Conventions for new tests

- Pure logic and rendering first; fake externals at the boundary
  (`monkeypatch`, temp SQLite via `temp_state_db`, `tmp_path`).
- Global registries (`HELP_REGISTRY`, `_pending_handlers`) must be isolated
  with the `clean_registries` fixture; access-control lists are
  monkeypatched, never read from the developer's real config.
- Assert callback-data payloads stay ≤ 64 bytes when building keyboards.
- Keep tests deterministic: no sleeps (stub `asyncio.sleep`), no network,
  no wall-clock dependence beyond injected timestamps.
