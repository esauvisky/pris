Send a Telegram message or file as the bot. Returns Telegram's API response.

- `target`: an account name ({{names}}), `<chat_id>`, or `<chat_id>:<topic_id>`. Must be an account with a Telegram id or `telegram.home_channel`; other targets error.
- `text`: sent as plain text with no Markdown rendering.
- `file_path`: absolute path to send as a document, using `text` as its caption (max 1024 chars; longer captions error without sending).

Do not use this to reply to the active conversation: your final answer is delivered automatically, and files for the current user go in `$PRIS_OUT_DIR`.
