# Telegram Bot

An async Telegram bot for downloads, uploads, archive handling, and optional Google Drive automation. The runtime is built on Python 3.12, `asyncio`, `uv`, and a Pyrogram-compatible client stack provided through the `kurigram` dependency.

This repository is organized around small plugin entrypoints plus reusable utilities. Command metadata is registered once and then reused for the interactive help menu, command/plugin enable-disable state, and handler binding at startup.

## Current Feature Set

- `aria2c` downloads from HTTP/HTTPS URLs, magnet links, torrent URLs, and attached or replied `.torrent` files
- Interactive `yt-dlp` flow for direct URLs or search queries, with audio/video selection and Telegram upload
- Telegram uploads from replied media, local files or folders inside `download_dir`, or URL downloads
- Optional Google Drive uploads, folder listing, and deletions
- Archive helpers for `.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.rar`, and `.7z`
- Shared per-chat status panel for downloads, uploads, and `ytdl` jobs, with cancellable operation IDs
- Global command and plugin enable-disable state persisted in SQLite
- Graceful shutdown and restart flow with post-restart confirmation

## How The Codebase Is Wired

1. `main.py` prepares runtime directories, initializes `bot_state.db`, starts `aria2c` when available, imports all plugins, and registers handlers on the live Telegram client.
2. `plugins/__init__.py` imports each plugin module. Those imports are intentional side effects: they queue commands and callback handlers.
3. `core/handler.py` provides `@command(...)` and `@on_callback_query(...)`. A single declaration both registers help metadata and defers handler binding until startup.
4. `core/filters.py` applies the base access policy plus command/plugin enabled-state checks before handlers run.
5. `core/message.py` wraps raw Telegram objects in `SafeMessage` and `SafeCallbackQuery` so common RPC operations retry cleanly on `FloodWait`.
6. `utils/aria2_client.py` owns the shared per-chat status panel and the task registry used by `/cancel`.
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

- `aria2c` on `PATH` for `/download`, magnet/torrent handling, URL-based `/upload`, and aria-backed cancellation
- Google OAuth2 authorized-user JSON or service-account JSON for Google Drive commands
- `cookies.txt` for `yt-dlp` when you need authenticated or age-gated access
- `7z` on `PATH` for `/zip` and `/unzip`
- `ffmpeg` on `PATH` for the best `yt-dlp` compatibility, HLS or m3u8 handling, and media remux or transcode steps

Missing optional dependencies should only disable the related feature set. The bot is designed to keep the rest of the runtime available.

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
status_message_edit_interval = 3.0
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
- `approved_ids`: optional list of Telegram IDs, either users or chats, allowed to use non-admin commands. When this list is empty, the bot runs in default-private mode and only admins can interact with it.
- `upload_mode`: `"document"` or `"smart"`. `"smart"` tries media-aware Telegram send methods when possible; `"document"` always uploads as a file.
- `download_dir`: directory used for downloads and temporary upload staging. The loader also accepts the legacy alias `DOWNLOAD_DIR`.
- `status_message_edit_interval`: minimum seconds between edits of the shared status panel used by `/download`, `/upload`, and `/ytdl`

### `[ytdl]`

- `cookies_file`: optional path to a Netscape-format cookies file used by `yt-dlp`

### `[gdrive]`

- `credentials_file`: optional path to a Google OAuth2 authorized-user JSON with `refresh_token`, or a service-account JSON key
- `service_account_file`: legacy alias for `credentials_file`
- `folder_id`: target Google Drive folder ID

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
- `/help`: open the interactive help menu
- `/download <url|magnet:|torrent-url>` or `/dl <...>`: download a direct file, magnet link, torrent URL, or `.torrent` attachment into `download_dir`
- `/ytdl <url or search query>`: interactive YouTube or media downloader and search flow
- `/cancel <id|all>`: cancel an active download, upload, or `ytdl` job. The ID comes from the shared status panel.
- `/zip <path> [password=<secret>]` or `/compress <...>`: compress a file or folder inside `download_dir` into a `.zip`
- `/unzip <archive> [password=<secret>]` or `/extract <...>`: extract a supported archive inside `download_dir`

### Admin-Only Commands

- `/restart`: restart the bot process
- `/shutdown`: stop the bot gracefully
- `/disable <command|plugin>`: disable a command or whole plugin globally
- `/enable <command|plugin>`: re-enable a disabled command or plugin
- `/plugins`: list plugins and per-command enabled or disabled status
- `/upload [-gd|-tg] [reply | <path in download_dir> | <folder in download_dir> | <https://url>]` or `/up`: upload to Telegram by default, or to Google Drive with `-gd`
- `/gdlist [search]` or `/gdl [search]`: list the configured Google Drive folder, optionally filtered by name
- `/gddel <fileId | driveLink>` or `/gdd <...>`: delete a Google Drive file or folder by raw ID or supported share link
- `/eval <python>` or `/ev <python>`: evaluate a Python snippet
- `/shell <command>` or `/sh <command>`: run a shell command asynchronously

## Typical Workflows

Download a file, then send it back to Telegram:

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

- The bot creates `download_dir` on startup and uses it for downloads plus temporary upload staging.
- `bot_state.db` stores disabled command state, disabled plugin state, and restart confirmation metadata.
- `aria2c` is started automatically on launch if the binary is available.
- The shared per-chat status panel merges aria2 downloads with tracked upload and `ytdl` operations.
- `/cancel all` cancels every active operation owned by the caller; admins can cancel any active operation in the chat.
- `/restart` persists the reply message ID so the next boot can confirm that the restart succeeded.
- Missing `aria2c`, Google credentials, `cookies.txt`, `7z`, or `ffmpeg` should degrade only the related functionality rather than crash the whole bot.

## Repository Map

- `main.py`: startup order, shutdown handling, restart loop, and signal wiring
- `core/config.py`: config loading, validation, and runtime path resolution
- `core/handler.py`: command and callback decorators plus deferred handler registration
- `core/filters.py`: base access and admin-only filters, plus enabled-state gating
- `core/message.py`: FloodWait-safe `SafeMessage` and `SafeCallbackQuery` wrappers
- `plugins/`: thin user-facing command entrypoints and callback handlers
- `utils/`: aria2, uploads, Google Drive, `yt-dlp`, lifecycle, filesystem, and database helpers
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
```

When extending the bot, keep handlers in `plugins/` small and move shared logic into `utils/` or `core/`. New commands should normally use `@command(...)` or `@on_callback_query(...)` so help registration and enable-disable wiring stay automatic.
