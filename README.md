# Telegram Bot

A modular Telegram bot built with Python 3.12 and [Pyrofork](https://github.com/Mayuri-Chan/pyrofork). It combines classic bot commands with practical media tooling:

- direct file downloads through `aria2c`
- interactive YouTube search and downloads through `yt-dlp`
- uploads back to Telegram
- optional Google Drive uploads, listing, and deletion
- runtime enable/disable controls for commands and plugins

The codebase is organized around small plugin modules, with command metadata automatically feeding the in-bot help menu.

## Highlights

- Plugin-based command system with centralized handler registration
- Graceful shutdown and restart flow
- Persistent command/plugin state stored in SQLite
- Per-chat download status panels with cancellable jobs
- YouTube URL download and search-driven selection flow
- Torrent and magnet support through `aria2c`
- Optional Google Drive integration using OAuth2 or a service account

## Requirements

Required:

- Python `3.12+`
- [uv](https://docs.astral.sh/uv/) for dependency management
- Telegram `api_id`, `api_hash`, and bot token

Optional, but needed for some features:

- `aria2c` on `PATH` for `/download`, `/aria`, URL-based `/upload`, and download cancellation
- Google OAuth2 authorized-user JSON or service account JSON for Google Drive commands
- `cookies.txt` for `yt-dlp` when you need authenticated or age-gated access
- `7z` (p7zip) on `PATH` for `/zip` and `/unzip` — required for **all** archive formats
  (compression, extraction, and password-protected archives).
  Install with `apt install p7zip-full` (Debian/Ubuntu) or `pacman -S p7zip` (Arch).
  Without it, both commands will return an error; the rest of the bot is unaffected.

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
upload_mode = "document"
download_dir = "downloads"
status_message_edit_interval = 10.0
```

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
- `approved_ids`: optional list of Telegram IDs (user or chat) permitted to use non-admin commands.
  When omitted or empty the bot operates in **default-private mode** — only admin users can interact
  with it. A group chat ID may be included to allow all members of that chat to use non-admin
  commands inside that chat. Approved IDs never gain access to admin-only commands.
- `upload_mode`: `"document"` or `"smart"`
- `download_dir`: directory used for downloads and temporary upload staging
  The config loader also accepts `DOWNLOAD_DIR` as an alias.
- `status_message_edit_interval`: minimum seconds between edits of the shared per-chat status panel
   Invalid, zero, or negative values fall back to the default `10.0` seconds.

`upload_mode = "smart"` makes Telegram uploads try media-aware send methods such as photo, video, or audio. `"document"` always sends raw files.

### `[ytdl]`

- `cookies_file`: optional path to a Netscape-format cookies file

### `[gdrive]`

- `credentials_file`: optional path to a Google OAuth2 authorized-user JSON
  with `refresh_token`, or a service account JSON key
- `service_account_file`: legacy alias for `credentials_file`
- `folder_id`: target Google Drive folder ID

For OAuth2, the file must already be an authorized-user credentials JSON
containing a refresh token. A client-secret-only file is not sufficient.

If Google Drive is not configured, the bot still runs; only Drive-specific commands are unavailable.

### Google Drive OAuth2 Setup

Use this flow if you want the bot to access Google Drive with your own Google
account instead of a service account.

1. Open [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project or select an existing one.
3. Enable the Google Drive API for that project.
   Open **APIs & Services** → **Library** → search for **Google Drive API** → click **Enable**.
4. Configure the OAuth consent screen.
   Open **APIs & Services** → **OAuth consent screen**.
   If you use a personal Gmail account, choose **External**.
   If the app is in testing mode, add your own Google account under **Test users**.
5. Create a desktop OAuth client.
   Open **APIs & Services** → **Credentials** → **Create Credentials** → **OAuth client ID**.
   Choose **Desktop app** as the application type.
6. Download the OAuth client JSON from Google Cloud and place it in the project root as `credentials.json`.
   This is the file downloaded from Google Cloud, not the final bot credentials file.
7. Generate the bot-ready authorized-user credentials file:

```bash
uv run python generate_gdrive_credentials.py credentials.json -o gdrive_credentials.json
```

8. The script will print a Google authorization URL in the terminal.
   Open it in your browser, sign in with the Google account you want the bot to use, and approve access.
9. After approval, Google will redirect back to `http://127.0.0.1:53682/`.
   When that succeeds, the script writes `gdrive_credentials.json`.
10. Point your bot config at the generated file:

```toml
[gdrive]
credentials_file = "gdrive_credentials.json"
folder_id = "your-google-drive-folder-id-here"
```

The generated `gdrive_credentials.json` is an OAuth2 authorized-user file that
contains a refresh token and can be used directly by the bot.

Notes:

- The generator script requests `https://www.googleapis.com/auth/drive`, which
  is sufficient for upload, list, permission changes, folder creation, and delete operations.
- Keep both `credentials.json` and `gdrive_credentials.json` private. Do not commit them.
- If the callback step fails, ensure that `127.0.0.1:53682` is reachable on your machine and rerun the script.

## Commands

### General

- `/start` — greet the user
- `/ping` — show bot latency
- `/help` — open the interactive help menu

### Media

- `/download <url>` or `/dl <url>` — download a direct file into the configured `download_dir`
- `/aria <magnet|torrent-url>` — download a magnet or torrent via `aria2c`
- `/ytdl <url or search query>` — interactive YouTube downloader/search flow
- `/cancel <id|all>` — cancel an active download or upload

### File Manager

- `/zip <path> [password=<secret>]` or `/compress <path> [password=<secret>]` — compress a file or folder inside `download_dir` into a `.zip` archive via `7z`; optionally encrypt with a password
- `/unzip <archive> [password=<secret>]` or `/extract <archive> [password=<secret>]` — extract an archive inside `download_dir` via `7z`; supports `.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.rar`, `.7z`; optionally decrypt with a password

  Live progress (%) is shown in the status message during long operations.
  If the archive contains a single top-level entry it is placed directly in `download_dir`.
  Archives with multiple entries are extracted into a subfolder named after the archive stem.

  > **Requires** `7z` on `PATH`. Both commands return an error if `7z` is not installed.

### Admin

- `/restart` — restart the bot process
- `/shutdown` — stop the bot gracefully
- `/disable <command|plugin>` — disable a command or whole plugin globally
- `/enable <command|plugin>` — re-enable a command or plugin
- `/plugins` — list plugin status and command availability
- `/eval <code>` or `/ev <code>` — evaluate Python
- `/shell <command>` or `/sh <command>` — run a shell command

### Admin Media / Drive

- `/upload` — upload a replied file, a local path in the configured `download_dir`, or a URL
- `/upload -gd ...` — upload to Google Drive instead of Telegram
- `/upload -tg ...` — explicitly upload to Telegram
- `/gdlist [search]` or `/gdl [search]` — list configured Drive folder contents
- `/gddel <fileId>` or `/gdd <fileId>` — delete a file or folder from Drive

## Typical Workflows

Download a file, then send it back to Telegram (assuming the default `download_dir = "downloads"`):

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
/aria magnet:?xt=urn:btih:...
```

## Runtime Notes

- The bot creates `download_dir` on startup and uses it for downloads and temporary upload staging.
- SQLite state is stored in `bot_state.db`.
- `aria2c` is started automatically on launch if the binary is available.
- If `aria2c` is missing, the bot still starts, but aria-backed commands stay unavailable.
- Restart confirmation is persisted so the bot can edit the previous restart message after boot.

## Project Layout

```text
.
├── core/        # config loading, filters, handler registration, safe wrappers
├── plugins/     # user-facing commands and callback handlers
├── utils/       # aria2, Google Drive, yt-dlp, DB, and helper utilities
├── main.py      # process entrypoint and lifecycle wiring
├── config.sample.toml
├── pyproject.toml
└── uv.lock
```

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
