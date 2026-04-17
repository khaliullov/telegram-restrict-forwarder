# Telegram Restrict Forwarder

A Python tool designed to forward messages from Telegram channels or groups that have "Restrict Saving Content" enabled. It bypasses these restrictions by downloading the media locally and re-uploading it to a target chat.

## Features

- **Bypasses Content Restrictions**: Forwards messages from chats where forwarding and saving are disabled.
- **Media Support**: Handles Photos, Videos, Voice Notes, Video Notes, Animations, Audio, and Documents.
- **Metadata Preservation**: Maintains captions, video dimensions, and audio metadata.
- **Session-Safe**: Re-fetches message data in each run to ensure TDLib `file_id` validity.
- **History Sync**: Can read both new messages and backfill old history.
- **SQLite Tracking**: Keeps track of forwarded messages to prevent duplicates.

## Prerequisites

- Python 3.8+
- [TDLib](https://github.com/tdlib/td) compiled for your system (e.g., `libtdjson.dylib` for macOS).
- Telegram API ID and Hash (from [my.telegram.org](https://my.telegram.org)).

## Installation

1. Clone the repository.
2. Create and activate a virtual environment:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```
3. Install dependencies:
   ```bash
   pip install python-telegram
   ```
4. Place your compiled [TDLib library](https://github.com/ForNeVeR/tdlib.native/releases/) (e.g., `libtdjson.dylib`) in the root directory.

## Usage

Run the script with your phone number, source chat name/ID, and target chat name/ID:

```bash
python main.py +1234567890 "Source Chat Title" "Target Chat Title" --read-limit 100 --write-limit 50
```

### Arguments:
- `phone`: Your Telegram phone number with country code.
- `source`: Title or ID of the chat to read from.
- `target`: Title or ID of the chat to forward to.
- `--read-limit`: Maximum number of messages to fetch from history (0 for unlimited).
- `--write-limit`: Maximum number of messages to forward in one run (0 for unlimited).

## How it works

1. **Phase 1: Reading**: The script scans the source chat and stores message metadata in a local SQLite database (`{phone}.sqlite`).
2. **Phase 2: Writing**: It iterates through unsent messages, downloads the media from Telegram's servers to a temporary folder, and then uploads it to the target chat using your account.

## Important Note

This tool uses your personal Telegram account. Use it responsibly and respect Telegram's Terms of Service.
