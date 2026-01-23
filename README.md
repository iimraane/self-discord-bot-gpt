# Discord AI Userbot (Selenium + OpenAI)

This project implements a Discord "userbot" using browser automation (Selenium) rather than the official Discord API. The script launches a controlled instance of Google Chrome, navigates to a specific text channel, and acts as a human user by reading the DOM (Document Object Model) and replying using OpenAI's GPT models.

## How It Works

The script operates in a continuous loop that mimics human interaction:

1. **Page Scraping:** It scans the chat window for list items (`<li>`) representing messages. It parses HTML elements to extract the author ID, username, timestamp, and message content.
2. **Filtering:** It automatically ignores its own messages, users on a blacklist, and messages older than 30 seconds (upon startup) to prevent replying to stale conversations.
3. **AI Decision Making:** When a relevant message is found (via a direct mention, a detected question, or a follow-up in a conversation), the script sends the recent chat history to OpenAI. The AI is instructed to return a JSON object deciding whether to reply (`reply: "text"`) or ignore (`reply: "null"`).
4. **Action:** If a reply is generated, Selenium automates the mouse and keyboard to click the "Reply" button on the specific message (creating a thread context) or types directly into the input box if the button fails.

## Prerequisites

To run this script, the following environment is required:

* **Python 3.x**
* **Google Chrome**
* **ChromeDriver** (usually managed automatically by Selenium, but ensure compatibility with your Chrome version).
* **OpenAI API Key** with available credits.

### Dependencies

Install the required Python packages:

```bash
pip install selenium openai

```

## Configuration

Since this script controls a user account via a browser, it requires specific configuration in the `main.py` file before execution.

### 1. Environment Variables

The script expects your OpenAI API key to be set in your system's environment variables for security.

* Variable Name: `OPENAI_API_KEY`

### 2. Script Constants

You must update the configuration section at the top of `main.py` to match your target server:

* `DISCORD_CHANNEL_URL`: The full URL of the channel to monitor.
* `CHANNEL_ID`: The numeric ID of that channel (must match the URL).
* `BOT_ID`: The Discord User ID of the account running this script.
* `ADMIN_ID`: Your personal Discord User ID (grants access to admin commands).
* `OPENAI_MODEL`: The model to use (e.g., `gpt-4o-mini`). *Note: The code defaults to "gpt-5-nano" which is likely a placeholder and should be changed to a valid model name.*

### 3. Browser Persistence

To avoid logging in via QR code every time the script restarts, the code uses a persistent Chrome profile.
Locate this line in `main.py`:

```python
options.add_argument("--user-data-dir=C:\\Temp\\chrome-data")

```

Update this path to a valid directory on your machine where Chrome can save cookies and session data.

*First Run Instructions:* Run the script once. A Chrome window will open. Manually log in to Discord in that window. Stop the script and restart it; the session will now be saved.

## Features and Logic

### Contextual Awareness

The bot maintains a short-term memory of the conversation. It creates a "Follow-up Window" of 2 minutes after replying to a user, making it more likely to respond to subsequent messages from that same user without needing a new trigger.

### Smart Triggers

The bot decides to engage based on several heuristics:

* **Direct Pings:** It always processes messages that mention the bot.
* **Questions:** Regex patterns detect questions directed at the bot (e.g., "Why...", "Do you think...").
* **Passive Mode:** Every 15 seconds, it evaluates the chat history to see if it should chime in naturally, even without a direct prompt.

### Safety and Moderation

* **Quiet Hours:** By default, the bot enters a "Ping Only" mode between 2:00 AM and 11:00 AM, where it ignores all messages unless explicitly mentioned.
* **Blacklist System:** The admin can ban specific users from interacting with the bot. This data is persisted in `blacklist.json`.
* Command: `*ban <UserID>`
* Command: `*unban <UserID>`.


* **Semantic Deduplication:** The script hashes recent replies to ensure the bot does not repeat the exact same sentence multiple times within a minute.
