# Privacy and data flow

[中文](PRIVACY.zh-TW.md) · [Back to README](../README.md)

XingYu has no cloud of its own and collects no usage data. Data is only sent to the services you set up:

| Data | Stored in | Sent to |
|---|---|---|
| Recordings of what you say | Not kept | The speech service you chose, or Google with Gemini Live. If the character uses a Gemini model and the speech service is not available, recordings also go to Google |
| Recordings for voice cloning | `gateway/data/voices/` | The speech service you chose, to recognize the text and to speak |
| Conversations | `gateway/data/`, the last 120 messages with each character | The character’s model. For memories and summaries, the model that writes them; for memories, along with up to 30 existing ones. What the character says also goes to the speech service |
| Long-term memories, affection | `gateway/data/` | The parts related to a conversation go to the same model with it (except Meta Muse). With semantic search, memories and what you say also go to the embedding service you chose |
| Heart rate, steps, battery | Not kept on the Gateway. The watch remembers the steps of the day | Sent to the Gateway while the watch is connected (heart rate and steps only once you allow them on the watch). **By default, not sent to any model.** Once turned on in **Settings → Watch & network**, sent with the conversation to the character’s model (except Meta Muse) |
| API keys, access key | `gateway/data/` or `.env`, not encrypted | Only used to connect to their own service |
| Logs | The logs of Docker or the system | Not sent. They contain the IP addresses of connections and the names of watches, and with Docker also the access key made on the first start |
| Web searches | Not kept separately | The search built into the model service, or the search service you chose: Tavily, or your own SearXNG, which asks search engines on the internet. What is found goes to the character’s model |

- If you set up a backup speech service, recordings and what the character says go there while the main one is not available.
- With tools (MCP) turned on, what a tool needs is sent to its service, such as Google Calendar. What the tool finds, such as your events, is sent to the character’s model.
- The search built into DeepSeek cannot always be used together with tools (MCP). When it cannot, the service you chose under **Settings → Web search** is used instead.
- With Meta Muse, conversations and the pairing data of the device are sent to Meta.
- After you agree to the license of the avatars, they are downloaded from GitHub. Installing `voice-cpu` downloads models from GitHub and Hugging Face. Adding SearXNG downloads it from Docker Hub.
- Once a day, the Gateway asks GitHub whether there is a newer version. GitHub sees your IP address; nothing about you or your installation is sent. You can turn this off under **Settings → About**, or before the first start with `UPDATE_CHECK_ENABLED=0` in `.env` (in the main folder for Docker, otherwise in `gateway/`).
- The watch keeps the address of the Gateway, its own pairing token, the list of characters and the avatars. API keys, conversations and memories stay on the Gateway.
