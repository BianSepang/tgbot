# Pyrofork Telegram Bot

This is a robust and maintainable Telegram bot created with Python and the [Pyrofork](https://github.com/Mayuri-Ouka/pyrofork) framework.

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
- **`config.toml`**: Holds bot credentials and configuration.
- **`main.py`**: The main bot process, encompassing configuration loading, command definitions, custom filters, and the Pyrofork client loop.
- **`pyproject.toml`** & **`uv.lock`**: Manage the project environment and dependencies securely using `uv`.
