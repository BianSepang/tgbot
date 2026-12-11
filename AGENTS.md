# AGENTS.md — working in this repo

Guidance for AI agents and contributors. `README.md` is the user-facing truth; this file is the maintainer/agent truth. If the two disagree, trust the code and fix both.

## Project snapshot

- Async Telegram bot: aria2c downloads, yt-dlp downloads, Telegram/Google Drive uploads, `7z` archives, admin control commands.
- Stack: Python `>=3.12`, `asyncio`, `uv`, `kurigram` (Pyrogram-compatible client; import as `pyrogram`), `aiohttp`, `aiosqlite`, `yt-dlp`, `meval`, `pillow`.
- Size: 34 `.py` files, ~12k lines. Entry point: `main.py`.
- Hermetic pytest suite in `tests/` (430 tests; no Telegram/network/binaries needed — externals faked). See `tests/README.md` for scope and rationale.

## Commands

```bash
uv sync                          # runtime deps
uv sync --group dev              # + ruff, pyright
cp config.sample.toml config.toml  # required before any import of core.config (see Gotchas)
uv run python main.py            # run bot
uv run pytest -q                 # hermetic test suite (tests/)
uv run ruff check .
uv run pyright
```

External binaries probed at runtime/import: `aria2c`, `ffmpeg`, `ffprobe`, `7z`. Check with `which aria2c ffmpeg ffprobe 7z` (or `Get-Command ...` on Windows).

## Repo map

| Path | Owns |
|---|---|
| `main.py` | Startup order (dirs → DB → aria2 daemon → plugins → handler registration), signal handling, restart loop (max 3 consecutive, `BOT_RESTART_COUNT` env, `os.execve`) |
| `tests/` | Hermetic pytest suite (see `tests/README.md`): guards, wiring, persistence, rendering; externals faked, temp SQLite/`tmp_path`, never real `config.toml` values |
| `core/config.py` | TOML parsing/validation, path resolution, all config constants. **Executed at import** — missing `config.toml`/`api_id`/`api_hash`/`bot_token` calls `sys.exit(1)` |
| `core/handler.py` | `@command(...)`, `@on_callback_query(...)`, deferred `_pending_handlers` queue, `register_handlers(client)` |
| `core/filters.py` | `base_access_filter`, `admin_filter`, `enabled_filter(command, plugin)` |
| `core/message.py` | `SafeMessage` / `SafeCallbackQuery` FloodWait-retry proxies; `message.flags` (dash tokens), `message.args` (flags stripped) |
| `plugins/` | Thin command/callback entrypoints only. Logic belongs in `utils/`/`core/` |
| `utils/aria2_client.py` | aria2c daemon lifecycle + JSON-RPC (`localhost:6800`), per-chat `ChatDownloadState`, shared status panel, task registry for `/cancel` |
| `utils/download_upload.py` | `StatusEntry`, panel text/progress formatting, Telegram media sending, transfer progress callbacks |
| `utils/ytdl_utils.py` | yt-dlp extraction/download (aria2c, ffmpeg-HLS, built-in fallback), format buttons, URL/format validation, search |
| `utils/ytdl_session.py` | In-memory ytdl/ytsearch callback sessions stored on the client object |
| `utils/gdrive_client.py` | Drive v3 via raw aiohttp: resumable 10 MB-chunk uploads with backoff, token cache, list/create-folder/delete, public permission |
| `utils/archive_utils.py` | `7z` subprocess wrapper: zip (`-mx=0` stored), unzip, progress parsing, password-required/wrong detection |
| `utils/media_utils.py` | ffprobe metadata, thumbnail processing (Pillow) / extraction (ffmpeg); `FFMPEG_AVAILABLE` import-time probe |
| `utils/path_utils.py`, `utils/fileio.py` | Path confinement under `download_dir`, folder walking (skips symlinks), async file IO |
| `utils/torrent_utils.py` | Magnet/torrent-URL detection, `.torrent` fetch capped at 10 MB |
| `utils/direct_link_generator/` | Regex-matched direct-link resolution (`base.py` protocol + ordered registry in `__init__.py`): link → generator → direct URL → aria2c, fallback to original URL on no-match/failure/unsafe output. Shared by `/download` URL branch and URL-mode `/upload`; add a host = new module + `register_generator(...)` import in `__init__.py` |
| `utils/help_registry.py` | `HELP_REGISTRY`, `COMMAND_PLUGIN_MAP`, `PLUGIN_COMMANDS_MAP` (populated by `@command`) |
| `utils/state_db.py` | SQLite `bot_state.db`: disabled commands/plugins, restart message; `PROTECTED_COMMANDS` |
| `utils/control_helpers.py` | Enable/disable target resolution, ambiguity keyboard, apply helpers |
| `utils/lifecycle.py` | Module-level `restart_event` shared by `plugins/admin.py` and `main.py` |
| `generate_gdrive_credentials.py` | Standalone PKCE loopback OAuth helper (port 53682, scope `drive`) |

## Architecture invariants — do not break

1. **No Pyrogram smart plugins.** Plugins are discovered by `plugins/__init__.py:load_plugins()` via `pkgutil.iter_modules` (names starting with `_` skipped). Import side effects queue handlers in `core/handler.py:_pending_handlers`; `main.py` calls `register_handlers(app)` after imports. A plugin raising on import is logged and skipped.
2. **New commands use `@command(...)`**, never raw `@Client.on_message`. The decorator registers help metadata and composes filters automatically: `command & enabled_filter & base_access_filter [& extra_filters]`. Callbacks use `@on_callback_query(pattern, extra_filters=...)`.
3. **Access model is filter-based**, not checked inside handlers:
   - `base_access_filter` passes if user ID ∈ `admins ∪ approved_ids` **or** chat ID ∈ `approved_ids`. Empty `approved_ids` ⇒ admins-only.
   - `admin_filter` passes only if user ID ∈ `admins`. Approved IDs never get admin commands.
   - `enabled_filter` checks SQLite. Protected names bypass the per-command check only — disabling a mixed plugin (e.g. `general`) still blocks its protected commands via the plugin check.
4. **Protected commands** (`utils/state_db.py:PROTECTED_COMMANDS`): `enable`, `disable`, `help`, `start`, `shutdown`, `restart`, `plugins`. They cannot be disabled; a plugin whose primary commands are all protected (`admin`, `control`) is itself protected. Changing this set means updating `state_db.py` and re-checking `plugins/control.py` status rendering.
5. **All user-supplied local paths stay inside `DOWNLOAD_DIR_PATH`.** Use `resolve_path_within` / `resolve_user_path_within` / `require_path_within` (`utils/path_utils.py`). Folder walks skip symlinks. Cleanup code must refuse paths outside the download dir (see `utils/aria2_client.py` partial-cleanup guards).
6. **Shared status panel is per-chat and mutated in place.** `ChatDownloadState` holds aria2 `entries`, generic `generic_entries`/`generic_tasks`, one `status_message`, rate-limited by `STATUS_MESSAGE_EDIT_INTERVAL_SECONDS` (code default and sample config both 10.0). Generic operations (upload/ytdl) register a `GenericTaskEntry(task, user_id, kind, cancel_event)` so `/cancel <id-prefix|all>` can find them. Respect `state.lock`; progress callbacks must be non-blocking and check the cancel event (`raise_if_cancelled`).
7. **Destructive side effects are intentional — preserve or explicitly document changes:**
   - Successful local `/upload` deletes source file(s); folder upload deletes each file after its success. Temp downloads (reply/URL/ytdl) are always deleted.
   - Google Drive uploads call `set_public_permission` (anyone-with-link reader). Folder uploads apply it to the configured root folder.
   - `/gddel` deletes immediately, no confirmation.
   - `/zip` overwrites an existing destination `.zip`.
8. **Callback data is limited to 64 bytes.** Existing flows strip selector operators from format IDs and reconstruct them server-side (see `plugins/ytdl.py` video-format handling). Keep new callback payloads short and validate with allowlists (`validate_format_id`, session-owner checks).
9. **Sessions are in-memory and owner-checked where stateful** (`utils/ytdl_utils.py:validate_session_owner`, gdlist sessions in `plugins/upload.py`). Help callbacks deliberately rely only on `base_access_filter`. On restart all sessions/panels/task registries vanish; only SQLite state (disabled commands/plugins, restart message) persists.
10. **External deps degrade per-feature, never crash startup:** aria2c (daemon optional, health-check restart in `health_check()`), Google credentials, cookies. Exceptions: `ffmpeg`+`ffprobe` hard-gate `/ytdl` only; `7z` hard-gates archive commands only. Both are probed **at import time** (`utils/media_utils.py:FFMPEG_AVAILABLE`, `plugins/filemanager.py:_SEVENZIP_BIN`) — installing them needs a restart.
11. **FloodWait handling:** prefer `SafeMessage`/`SafeCallbackQuery` methods (retry once). Long uploads (`plugins/upload.py`) additionally retry `FloodWait` up to 3 times around media sends.

## Behavior references (verify before changing)

- Download monitor: 3 s poll, BT peer counts only when `numSeeders` present, magnet metadata pivot via `followedBy`, 30 min stall timeout (`plugins/download.py`).
- aria2 daemon flags: localhost RPC 6800, split 10, max concurrent 1000, `--seed-time=0`, `--max-upload-limit=1K`, tracker list fetched from ngosang at startup (best-effort) — `utils/aria2_client.py:start_daemon`.
- ytdl engine order: aria2c direct streams → ffmpeg for HLS → yt-dlp built-in for adaptive (`http_dash_segments`, `ism`, `f4m`). Search is `ytsearch10:`; video buttons capped at 8 deduped by (height, codec, is_hls).
- URL validation (`utils/ytdl_utils.py:validate_url`): http/https only, literal private/loopback IPs rejected, **hostnames not DNS-resolved** — known SSRF caveat, don't regress the IP checks.
- HTML-result guard: completed aria2 downloads are content-sniffed (`utils/download_upload.py:is_html_file`); HTML pages are deleted and reported with a persistent abort message (panel entries are cleaned up on completion and vanish silently), in both `/download` monitor and URL-mode `/upload`. Directory results are exempt.
- Drive: token cache in module globals (single-flight via lock), uploads resumable with 1/2/4/8/16 s backoff, list page size 20, `supportsAllDrives=true`.
- Debug commands are admin-only by design (`/eval` via `meval` with `client/message/asyncio/os/re/sys` in scope; `/shell` 120 s timeout; >4096 chars sent as `.txt` file).

## Gotchas

- Importing `core.config` (transitively, almost every module) exits the process if `config.toml` is missing/invalid — create it from `config.sample.toml` before running scripts, `compileall` is fine but imports are not.
- `config.toml`, `bot_state.db`, `*.session`, `cookies.txt`, `credentials.json`, `gdrive_credentials.json`, `downloads/` are gitignored — never commit them.
- `SafeMessage.args`/`flags` strip dash tokens; commands that need raw tokens (password forms) read `message.command` directly.
- Restart flow is fragile by design: `/restart` persists message IDs via `save_restart_message`, sets `restart_event`, sends SIGTERM to self; `main.py` re-execs. Don't reorder shutdown steps (aria2 partial cleanup runs there).
- SQLite reads fail open (default enabled) — see `utils/state_db.py:is_command_enabled`.
- Windows is a first-class dev platform here (`os.execve` restart, `7z`/`ffmpeg` PATH probes); avoid POSIX-only assumptions in new code.

## Making changes

1. Put logic in `utils/`/`core/`; keep `plugins/` handlers thin.
2. New/changed commands: use `@command`/`@on_callback_query` with correct `plugin=` key (must match `PLUGIN_COMMANDS_MAP` semantics), aliases listed there, `extra_filters=admin_filter` for admin-only.
3. Schema changes: extend `utils/state_db.py:init_db` tables; there are no migrations.
4. Update `README.md` command reference + runtime notes in the same change, especially anything destructive, permission-granting, or dependency-gating.
5. Run `uv run pytest -q`, `uv run ruff check .` and `uv run pyright` (config targets py312, line length 100). Behaviour changes to guards/wiring/rendering need tests in `tests/` (isolate global registries with `clean_registries`; fake externals with monkeypatch/tmp DB — see `tests/README.md`).
6. Keep comments/docstrings concise; match surrounding style (heavy `TypedDict` use, module docstrings, `asyncio.to_thread` for blocking IO).
