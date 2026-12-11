# Telegram Bot

An async Telegram bot for downloads, uploads, archive handling, and optional Google Drive automation. The runtime is built on Python 3.12, `asyncio`, `uv`, and a Pyrogram-compatible client stack provided through the `kurigram` dependency.

This repository is organized around small plugin entrypoints plus reusable utilities. Command metadata is registered once and then reused for the interactive help menu, command/plugin enable-disable state, and handler binding at startup.

> **Destructive-behavior warning:** successful `/upload` from a local path deletes the local source file (single file and every file in a folder upload), temporary downloads are always cleaned up, Google Drive uploads are made anyone-with-the-link readable, and `/gddel` permanently deletes immediately with no confirmation step. See [Runtime Notes](#runtime-notes) before using those commands.

## Current Feature Set

- `aria2c` downloads from HTTP/HTTPS URLs, magnet links, torrent URLs (remote `.torrent` fetch capped at 10 MB), and attached or replied `.torrent` files. Completed files stay in `download_dir`; downloads with no progress for 30 minutes are auto-cancelled.
- Interactive `yt-dlp` flow for direct URLs or YouTube search (10 results), with audio/video selection, per-format quality buttons, native/MP3/MP4 output choice, and Telegram upload. Requires both `ffmpeg` and `ffprobe` on `PATH`.
- Telegram uploads from replied media, local files or folders inside `download_dir`, or URL downloads. Successful local uploads delete the local file(s).
- Optional Google Drive uploads (resumable, 10 MB chunks), folder mirroring for folder uploads, paginated folder listing (20 items/page), and admin-only deletion by file ID or share link.
- Archive helpers backed by `7z` for `.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.rar`, and `.7z`. `/zip` stores without compression (`7z a -mx=0`).
- Shared per-chat status panel for downloads, uploads, and `ytdl` jobs, with cancellable operation IDs (`/cancel <id-prefix|all>`).
- Global command and plugin enable-disable state persisted in SQLite (`bot_state.db`).
- Graceful shutdown and restart flow with post-restart confirmation (max 3 consecutive restarts).

## How The Codebase Is Wired

1. `main.py` prepares runtime directories, initializes `bot_state.db`, starts `aria2c` when available, imports all plugins, and registers handlers on the live Telegram client.
2. `plugins/__init__.py` discovers plugin modules dynamically with `pkgutil.iter_modules` (skipping names starting with `_`). Those imports are intentional side effects: they queue commands and callback handlers. A plugin that fails to import is skipped with a warning; remaining plugins still load.
3. `core/handler.py` provides `@command(...)` and `@on_callback_query(...)`. A single declaration both registers help metadata and defers handler binding until startup.
4. `core/filters.py` applies the base access policy plus command/plugin enabled-state checks before handlers run.
5. `core/message.py` wraps raw Telegram objects in `SafeMessage` and `SafeCallbackQuery` so common RPC operations (`edit_text`, `delete`, `edit_message_text`, `answer`) retry once on `FloodWait`.
6. `utils/aria2_client.py` owns the aria2c daemon, per-chat download state, the shared status panel registry, and the task registry used by `/cancel`. Panel rendering helpers live in `utils/download_upload.py`.
7. `utils/state_db.py` stores disabled commands/plugins and restart confirmation state in SQLite.

This repo does not use Pyrogram smart plugins. Startup is explicit: plugins are imported first, then the queued handlers are attached to the client.

## Plugin Map

- `plugins/general.py`: `/start`, `/ping`
- `plugins/help.py`: interactive `/help` categories and callback navigation
- `plugins/download.py`: `/download`, `/dl`, `/cancel`
- `plugins/ytdl.py`: `/ytdl` URL/search flow and format selection callbacks
- `plugins/filemanager.py`: `/zip`, `/compress`, `/unzip`, `/extract`
- `plugins/upload.py`: `/upload`, `/up`, `/gdlist`, `/gdl`, `/gddel`, `/gdd`
- `plugins/control.py`: `/enable`, `/disable`, `/plugins`
- `plugins/admin.py`: `/restart`, `/shutdown`
- `plugins/debug.py`: `/eval`, `/ev`, `/shell`, `/sh`

## Requirements

Required:

- Python `3.12+`
- [uv](https://docs.astral.sh/uv/) for dependency management
- Telegram `api_id`, `api_hash`, and bot token

Optional, but needed for some features:

- `aria2c` on `PATH` for `/download`, magnet/torrent handling, URL-based `/upload`, and aria-backed cancellation. Started automatically at launch; a health check restarts it if it becomes unresponsive.
- `ffmpeg` **and** `ffprobe` on `PATH` — both are required for `/ytdl` (the command refuses to run otherwise, even though the bot itself keeps running). Also used for thumbnails, media metadata, HLS handling, and remux/transcode steps. Checked at import time, so installing them requires a bot restart.
- `7z` on `PATH` for `/zip` and `/unzip`. Checked at import time, so installing it requires a bot restart.
- Google OAuth2 authorized-user JSON or service-account JSON for Google Drive commands.
- `cookies.txt` for `yt-dlp` when you need authenticated or age-gated access.
- `pillow` (installed dependency) is used to normalize thumbnails; upload falls back to the unprocessed thumbnail if it is unavailable.

Missing optional dependencies degrade only the related feature set. The bot is designed to keep the rest of the runtime available.

## Quick Start

1. Install dependencies:

```bash
uv sync
```

2. Create your runtime config:

```bash
cp config.sample.toml config.toml
```

3. Edit `config.toml` and fill in at least:

```toml
[bot]
api_id = 1234567
api_hash = "your-api-hash"
bot_token = "123456789:your-bot-token"
admins = [123456789]
approved_ids = [123456789]
upload_mode = "document"
download_dir = "downloads"
status_message_edit_interval = 10.0
```

If you want non-admin users, or an entire group chat, to use the bot, add their user IDs or chat IDs to `approved_ids`.

4. Start the bot:

```bash
uv run python main.py
```

## Configuration

The bot reads `config.toml` at startup and exits immediately if required values are missing.

### `[bot]`

- `api_id`: Telegram API ID from `https://my.telegram.org`
- `api_hash`: Telegram API hash from `https://my.telegram.org`
- `bot_token`: Bot token from `@BotFather`
- `admins`: Telegram user IDs allowed to use admin-only commands
- `approved_ids`: optional list of Telegram IDs, either users or chats, allowed to use non-admin commands. When this list is empty, the bot runs in default-private mode and only admins can interact with it. Approved IDs never gain access to admin-only commands.
- `upload_mode`: `"document"` or `"smart"`. `"smart"` sends audio/video MIME types with `send_audio`/`send_video` and everything else (including photos) as a document; `"document"` always uploads as a file.
- `download_dir`: directory used for downloads and temporary upload staging. The loader also accepts the legacy alias `DOWNLOAD_DIR`.
- `status_message_edit_interval`: minimum seconds between edits of the shared status panel used by `/download`, `/upload`, and `/ytdl`. Falls back to `10.0` when omitted or invalid. The shipped `config.sample.toml` also sets `10.0`.

### `[ytdl]`

- `cookies_file`: optional path to a Netscape-format cookies file used by `yt-dlp`. Defaults to `cookies.txt` in the working directory when omitted.

### `[gdrive]`

- `credentials_file`: optional path to a Google OAuth2 authorized-user JSON with `refresh_token`, or a service-account JSON key
- `service_account_file`: legacy alias for `credentials_file`
- `folder_id`: target Google Drive folder ID. Uploads without an explicit folder go to this folder; `/gdlist` requires it to be set.

For OAuth2, the file must already be an authorized-user credentials JSON containing a refresh token. A client-secret-only file is not sufficient.

If Google Drive is not configured, the bot still runs; only Drive-specific commands are unavailable.

### Google Drive OAuth2 Setup

Use this flow if you want the bot to access Google Drive with your own Google account instead of a service account.

1. Open [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project or select an existing one.
3. Enable the Google Drive API for that project.
4. Configure the OAuth consent screen.
5. Create a desktop OAuth client.
6. Download the OAuth client JSON from Google Cloud and place it in the project root as `credentials.json`.
7. Generate the bot-ready authorized-user credentials file:

```bash
uv run python generate_gdrive_credentials.py credentials.json -o gdrive_credentials.json
```

8. Open the authorization URL printed by the script and approve access.
9. After Google redirects back to `http://127.0.0.1:53682/`, the script writes `gdrive_credentials.json`.
10. Point your bot config at the generated file:

```toml
[gdrive]
credentials_file = "gdrive_credentials.json"
folder_id = "your-google-drive-folder-id-here"
```

Notes:

- The generator requests `https://www.googleapis.com/auth/drive`, which is enough for upload, list, permission changes, folder creation, and delete operations.
- Keep both `credentials.json` and `gdrive_credentials.json` private. Do not commit them.
- If the callback step fails, ensure that `127.0.0.1:53682` is reachable on your machine and rerun the script.

## Command Reference

### Commands For Admins And Approved IDs

- `/start`: greet the user
- `/ping`: show current bot latency
- `/help`: open the interactive help menu (categories are dynamic; disabled commands/plugins are tagged `[disabled]`)
- `/download <url|magnet:|torrent-url>` or `/dl <...>`: download a direct file, magnet link, torrent URL, or `.torrent` attachment into `download_dir`. Also accepts a message with a `.torrent` attachment, or replying to a `.torrent` file. Remote `.torrent` files are capped at 10 MB. The completed file is **not** sent automatically — the reply gives its local path, then use `/upload`. Downloads stall-cancel after 30 minutes without progress. Plain URLs first pass through the direct-link resolver (`utils/direct_link_generator/`): when a registered regex generator matches, the bot announces it, generates a direct URL (with any needed headers/filename), and downloads that instead; with no match or on generator failure it falls back to the original URL. URL-mode `/upload` resolves the same way.
- `/ytdl <url or search query>`: interactive media downloader and search flow. Requires `ffmpeg` + `ffprobe`. A URL offers Audio/Video, then a format list (up to 8 video formats; audio formats deduplicated by codec/bitrate), then a native/MP3 (audio) or native/MP4 (video) output choice where applicable. A text query searches YouTube (10 results) and continues through the same flow. The result is uploaded to Telegram and temporary files are deleted.
- `/cancel <id|all>`: cancel an active download, upload, or `ytdl` job by ID prefix from the shared status panel. Ambiguous prefixes list matches instead of cancelling. `/cancel all` cancels every active operation owned by the caller; admins can cancel any operation in the chat.
- `/zip <path> [password=<secret>]` or `/compress <...>`: store a file or folder inside `download_dir` into a `.zip` (stored, no compression; an existing destination `.zip` is overwritten). `password=` is only recognized as the final token.
- `/unzip <archive> [password=<secret>]` or `/extract <...>`: extract a supported archive (`.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.rar`, `.7z`) inside `download_dir`. Single-entry archives extract their entry directly beside the archive; multi-entry archives extract into a folder named after the archive stem. Password-protected and wrong-password failures are reported distinctly.
- `/upload [-gd|-tg] [reply | <path in download_dir> | <folder in download_dir> | <https://url>]` or `/up`: upload to Telegram by default, or to Google Drive with `-gd`. URL mode requires `aria2c`. Folder mode uploads every non-empty file recursively (symlinks skipped); for Google Drive it mirrors the folder tree, including empty subdirectories, under a new folder named after the local folder. **On success the local source file(s) are deleted**; temporary downloads (replied media, URL mode) are always deleted.
- `/gdlist [search]` or `/gdl [search]`: list direct children of the configured Google Drive folder (20 per page, Prev/Next buttons), optionally filtered by name substring.

### Admin-Only Commands

- `/restart`: restart the bot process (max 3 consecutive restarts before the process exits)
- `/shutdown`: stop the bot gracefully
- `/disable <command|plugin>`: disable a command or whole plugin globally. Protected commands (`enable`, `disable`, `help`, `start`, `shutdown`, `restart`, `plugins`) cannot be disabled, and plugins whose commands are all protected (`admin`, `control`) cannot be disabled either. When a name matches both a command and a plugin, an inline keyboard asks which one to toggle.
- `/enable <command|plugin>`: re-enable a disabled command or plugin
- `/plugins`: list plugins and per-command enabled or disabled status
- `/gddel <fileId | driveLink>` or `/gdd <...>`: permanently delete a Google Drive file or folder by raw ID or share link (`/file/d/<id>`, `/open?id=`, `/drive/folders/<id>`, `/drive/folders?id=`). Deletion is **immediate — there is no confirmation step**.
- `/eval <python>` or `/ev <python>`: evaluate a Python snippet (output over 4096 characters is sent as a file)
- `/shell <command>` or `/sh <command>`: run a shell command asynchronously (120 s timeout; output over 4096 characters is sent as a file)

## Typical Workflows

Download a file, then send it back to Telegram (the local copy is removed after a successful upload):

```text
/download https://example.com/file.zip
/upload downloads/file.zip
```

Upload a replied Telegram file to Google Drive:

```text
/upload -gd
```

Download from YouTube by search query:

```text
/ytdl never gonna give you up
```

Download a torrent or magnet:

```text
/download magnet:?xt=urn:btih:...
```

Reply to a `.torrent` file and start the download:

```text
/download
```

## Runtime Notes

- The bot creates `download_dir` on startup and uses it for downloads plus temporary upload staging. All user-supplied local paths are confined to this directory; attempts to escape it are rejected.
- On startup, once the client is connected, the bot logs an info line confirming it is running along with the bot's name, username, and numeric ID (falling back to a plain running message if the identity cannot be fetched).
- `bot_state.db` stores disabled command state, disabled plugin state, and restart confirmation metadata. Everything else is in-memory only — status panels, `ytdl`/`gdlist` callback sessions, the aria2 task registry, and the Drive token cache are lost on restart.
- `aria2c` is started automatically on launch if the binary is available, listening on `localhost:6800` RPC only. Stopping the daemon removes partial downloads and `.aria2` sidecar files inside `download_dir`.
- The shared per-chat status panel merges aria2 downloads with tracked upload and `ytdl` operations.
- `/cancel all` cancels every active operation owned by the caller; admins can cancel any active operation in the chat.
- Completed URL downloads are sniffed for HTML content (`utils.download_upload.is_html_file`): when a link serves an HTML page instead of a file, the download is aborted, the HTML file (and any `.aria2` sidecar) is deleted, and a persistent abort message is sent — the status panel alone is cleaned up on completion and would otherwise disappear without explanation. This applies to `/download` and URL-mode `/upload`.
- `/restart` persists the reply message ID so the next boot can confirm that the restart succeeded.
- Successful `/upload` deletes local source file(s); failed uploads keep local sources. Replied-media and URL-mode temporary files are always cleaned up, as are `ytdl` downloads after Telegram upload. Completed `/download` files are kept until uploaded or removed manually.
- Every Google Drive upload is granted anyone-with-the-link reader permission. For folder uploads the permission is applied once to the configured root folder.
- URL validation accepts only public HTTP/HTTPS URLs and rejects literal private/loopback IP addresses. Domain names are **not** DNS-resolved during validation, so a public hostname resolving to a private address is not blocked by this check alone.
- Missing `aria2c`, Google credentials, `cookies.txt`, `7z`, or `ffmpeg`/`ffprobe` degrade only the related functionality rather than crash the whole bot — but `7z` and `ffmpeg`/`ffprobe` availability is probed at import time, so installing them requires a bot restart to take effect.

## Repository Map

- `main.py`: startup order, shutdown handling, restart loop, and signal wiring
- `core/config.py`: config loading, validation, and runtime path resolution
- `core/handler.py`: command and callback decorators plus deferred handler registration
- `core/filters.py`: base access and admin-only filters, plus enabled-state gating
- `core/message.py`: FloodWait-safe `SafeMessage` and `SafeCallbackQuery` wrappers
- `plugins/`: thin user-facing command entrypoints and callback handlers
- `utils/aria2_client.py`: aria2c daemon lifecycle, RPC client, per-chat state, shared status panel
- `utils/download_upload.py`: transfer progress tracking, Telegram media sending, panel text rendering
- `utils/ytdl_utils.py`, `utils/ytdl_session.py`: yt-dlp workers, format/search helpers, callback session state
- `utils/gdrive_client.py`: Google Drive resumable uploads, listing, folder creation, deletion, permissions
- `utils/archive_utils.py`: `7z`-backed zip/unzip with progress and password-error detection
- `utils/media_utils.py`: ffprobe metadata, thumbnail processing/extraction
- `utils/path_utils.py`, `utils/fileio.py`: path confinement, folder collection, async file helpers
- `utils/torrent_utils.py`: magnet/torrent detection, bounded `.torrent` fetch
- `utils/direct_link_generator/`: regex-matched direct-link resolution shared by `/download` and URL-mode `/upload` (fallback to the original URL)
- `utils/help_registry.py`, `utils/control_helpers.py`, `utils/state_db.py`: help/command registries, enable-disable logic, SQLite state
- `utils/lifecycle.py`: shared restart signal
- `generate_gdrive_credentials.py`: helper for producing an OAuth2 authorized-user credentials file

## Development

Install dev tools:

```bash
uv sync --group dev
```

Run checks:

```bash
uv run ruff check .
uv run pyright
uv run pytest -q
```

The hermetic test suite in `tests/` covers config/path confinement, access filters, SQLite state, handler/plugin wiring, message proxies, formatting/panel rendering, yt-dlp validation, and archive/aria2/Drive helpers with external processes and network faked — see `tests/README.md` for scope and rationale. See `AGENTS.md` for contributor/agent conventions (handler wiring, access model, protected commands, path confinement, and state ownership).

When extending the bot, keep handlers in `plugins/` small and move shared logic into `utils/` or `core/`. New commands should normally use `@command(...)` or `@on_callback_query(...)` so help registration and enable-disable wiring stay automatic.
