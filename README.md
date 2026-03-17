# Pyrofork Telegram Bot

This is a robust and maintainable Telegram bot created with Python and the [Pyrofork](https://github.com/Mayuri-Chan/pyrofork) framework.

## Requirements
- Python 3.12+
- [uv](https://github.com/astral-sh/uv) (for package management)

## Setup Instructions

1. **Install uv** (If you don't already have it):
   ```bash
   pip install uv
   ```

2. **Configure your credentials**:
   A sample `config.toml` file is already created in the project root. You must populate it with your own credentials:

   ```toml
   [bot]
   api_id = 1234567 # Replace with your API ID from my.telegram.org
   api_hash = "your_api_hash_here" # Replace with your API Hash
   bot_token = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11" # Replace with your Bot Token from @BotFather
   admins = [123456789, 987654321] # List of user IDs that are allowed to restart/shutdown the bot
   ```
   *To find your Telegram App `api_id` and `api_hash`, visit [my.telegram.org](https://my.telegram.org/).

3. **Dependencies**:
   Dependencies are managed using `uv`. They should be automatically picked up, but if you need to install them or sync the environment manually, you can run:
   ```bash
   uv sync
   ```

## Running the Bot

You can run your bot via `uv` so it uses the proper isolated environment:

```bash
uv run python main.py
```

## Features and Commands

- `/start` - Greets you. (Available to anyone)
- `/ping` - Replies with the current bot latency. (Available to anyone)
- `/restart` - Restarts the bot process gracefully. **(Admins Only)**
- `/shutdown` - Turns the bot off gracefully. **(Admins Only)**
- **Ctrl+C** triggers a graceful shutdown.

## Code Structure
This bot is built using a modular architecture utilizing Pyrogram's "Smart Plugins". This allows for commands and features to be neatly organized rather than cluttered in a single file.

- **`config.toml`**: Holds bot credentials, API keys, and configurations.
- **`main.py`**: The minimalist entry point script. It handles logging, binds graceful exits, initializes the `Client`, and loads all plugins.
- **`core/`**: Central utilities directory.
  - `config.py`: Parses the `.toml` file and safely exposes configuration variables.
  - `filters.py`: Contains custom event filters, such as checking if a user is an administrator (`admin_filter`).
- **`plugins/`**: The directory where all bot commands live. The client automatically registers these on startup.
  - `general.py`, `admin.py`, etc.
- **`pyproject.toml`** & **`uv.lock`**: Manage the project environment and dependencies securely using `uv`.

## Creating New Commands (Plugins)
Thanks to the Smart Plugin system, adding new features is incredibly easy. You just need to create a new `.py` file inside the `plugins/` directory.

Here is an example structure to add an `/echo` command:
```python
# plugins/echo.py

from pyrogram import Client, filters
from pyrogram.types import Message

@Client.on_message(filters.command("echo"))
async def echo_command(client: Client, message: Message):
    # Ensure there is text to echo after the command
    if len(message.command) > 1:
        text = message.text.split(None, 1)[1]
        await message.reply_text(text)
    else:
        await message.reply_text("Please provide something to echo!")
```
Once you save this file, simply restart your bot and the `/echo` command will automatically register!
