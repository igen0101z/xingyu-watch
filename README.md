<p align="center">
<img src="docs/images/banner.en_new.png" alt="XingYu: Check the time, stay for a chat. Seven watches in a row, each with a character on it" width="100%">
</p>

<p align="center">A little AI voice assistant for your watch</p>

<p align="center"><sub>In beta 🌱 Found a problem? <a href="https://github.com/igen0101z/xingyu-watch/issues">Let me know</a></sub></p>

<p align="center"><b>English</b> · <a href="README.zh-TW.md">中文</a></p>

<div align="center">
<table>
<tr>
<td align="center"><img src="docs/images/talk.en.webp" alt="Asked “What’s on my calendar tomorrow?”, the character answers with moving lips and subtitles below" width="240"><br><b>Talk</b><br>Tap the button and speak</td>
<td align="center"><img src="docs/images/switch.en.webp" alt="Holding the date opens a menu with the other characters" width="240"><br><b>Choose a character</b><br>Hold the date to switch</td>
<td align="center"><img src="docs/images/touch.en.webp" alt="The character looks at the finger, then closes her eyes with hearts when patted" width="240"><br><b>Interact</b><br>Tap the character for a reaction</td>
</tr>
</table>
</div>

<p align="center"><b><a href="https://igen0101z.github.io/xingyu-watch/">Try the demo</a></b><br><sub>Nothing to install. The conversations are scripted.</sub></p>

## No watch? Chat in the browser

The same characters and the same memories, on a computer, tablet or phone.

![The chat page of the web console: characters on the left, the conversation in the middle, and the animated character with affection and memories on the right](docs/images/chat.en.png)

<details>
<summary>More screenshots: first use, phone</summary>

<p align="center">
<img src="docs/images/home.en.png" alt="First use: choosing a character" width="620">
&nbsp;
<img src="docs/images/phone.en.png" alt="The chat page on a phone" width="190">
</p>

</details>

<sub>Original characters: [ZipZipPipe](https://space.bilibili.com/4168597) ([the “AI娘化” series](https://www.pixiv.net/artworks/148186519)); the whale girl is based on the one by [上善无形](https://space.bilibili.com/4456176). Character sheets: [lmy414/ai-chan-sheets](https://github.com/lmy414/ai-chan-sheets). Separated into layers and modified. The pictures on this page are licensed under [CC BY-NC-SA 4.0](docs/images/NOTICE.md) (non-commercial). This is a personal project and is not affiliated with any AI company.</sub>

## Features

- **Characters that move**: they blink, look at you and move their lips as they speak. Seven character templates are included, and you can make your own characters and import your own avatars.
- **Any model you like**: local ones with Ollama, LM Studio, oMLX, llama.cpp, vLLM or SGLang, or Gemini, Claude, DeepSeek, Grok, GLM, OpenAI, OpenRouter and other compatible services. Gemini Live and Meta Muse are in beta.
- **Web search**: some models have it built in, and the others can use Tavily or your own SearXNG.
- **Three languages, your own voices**: characters speak Chinese, Japanese or English, with subtitles in another language if you want. Clone a voice from a recording, describe one, or use a built-in one.
- **Long-term memory and tools**: things worth remembering are saved automatically, and you can view, edit and delete them at any time. The conversation itself is kept for the last 120 messages with each character. Connect Google Calendar, Home Assistant and other MCP tools.

## How it works

```mermaid
flowchart LR
    subgraph devices["Your devices"]
        direction TB
        watch["Watch app<br/>Wear OS, Kotlin"]
        web["Web console<br/>computer, tablet, phone"]
        watch ~~~ web
    end
    subgraph home["Your own host"]
        direction TB
        gateway["Gateway<br/>Python, FastAPI"]
        data[("Chats, memories, settings<br/>SQLite, JSON")]
        gateway --- data
    end
    subgraph services["Services you choose"]
        direction TB
        llm["Chat model<br/>local or cloud"]
        voice["Speech service (optional)<br/>recognition and voices"]
        tools["MCP tools (optional)"]
        llm ~~~ voice ~~~ tools
    end
    devices <-->|WebSocket| home
    home --> services
```

## Installation

You need a computer, NAS or small server, and a chat model (an API key for a cloud service, or a local model you host). The Gateway does not need a graphics card. Speech and the watch are optional.

| Where it runs | Recommended |
|---|---|
| A NAS, a small server or a Mac | Docker, as shown below |
| A Windows PC | The [Windows installer](docs/INSTALL.md#windows), which needs neither Docker nor Python |
| Debian or Ubuntu | Docker, or [a system service](docs/INSTALL.md#debian-ubuntu) |

```bash
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch
docker compose up -d
docker compose logs watchbot-gateway
```

1. Find the access key in the logs, open `http://<host IP>:18765` and sign in.
2. Choose whether to download the avatars (they have their own license), then choose a character.
3. In **Settings → Chat models**, enter an API key or the address of your local model, and choose a model.

| Next | |
|---|---|
| [Add speech](docs/INSTALL.md#speech) | Works without a graphics card too |
| [Add web search](docs/INSTALL.md#web-search) | For models that cannot search by themselves |
| [Connect a watch](docs/INSTALL.md#watch) | A round watch with Wear OS 3 or later. Tested on a Galaxy Watch 8, and in emulators with Wear OS 3, 4 and 6 |
| [Connect from outside, forgotten key](docs/INSTALL.md#access-key-and-security) | HTTPS, VPN, generating a new key |

## Privacy

XingYu has no cloud of its own and collects no usage data. Conversations, memories and API keys stay on your host, and only what a conversation needs is sent to the services you set up. See [Privacy and data flow](docs/PRIVACY.md) for details, and [SECURITY.md](SECURITY.md) for how to report a vulnerability.

## Development

Requires Python 3.14.

```bash
cd gateway
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest tests -q -n 4
```

| Folder | Contents |
|---|---|
| `gateway/app/` | Gateway (Python): chat engines, speech, memory, tools, sign-in |
| `gateway/static/console/` | Web console (Vue, no build step) |
| `wear-app/` | Watch app (Kotlin). Test it with `./gradlew testDebugUnitTest` |
| `voice-cpu/` | Speech service that only needs a CPU |

`tests/ui` tests the console in Chrome and is skipped when Chrome is not installed.

## Known limitations

- **Your own avatars need adjusting by hand.** After you import a `.psd` from See-through, the avatar studio can change positions and motion, but it cannot repair parts that were not separated properly, add a single layer, or set the closed eyes of a smile yet. The seven included avatars are already adjusted.

## Roadmap

Where XingYu may go next, with no promises on timing.

- Group chats with several characters
- A phone app that also works without a separate Gateway
- watchOS support

## License

- **Program: [MIT](LICENSE)**. Third-party code and fonts keep their own licenses: see `gateway/static/vendor/`, `gateway/app/muse_sdk/NOTICE`, `voice-cpu/NOTICE` and `wear-app/NOTICE`.
- **Avatars and the pictures on this page: [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/), non-commercial.** The avatars are in a separate repository, [`xingyu-watch-art`](https://github.com/igen0101z/xingyu-watch-art). Its NOTICE lists the authors and what was changed.

The characters are fan works. They are not affiliated with or endorsed by OpenAI, Google, Anthropic, DeepSeek, xAI, Alibaba, Zhipu, Meta or any other company. The logos on the characters belong to those companies.

## Acknowledgements

- [@AkemoriAkane](https://x.com/AkemoriAkane/status/2130243002304196878): a character that moves on a watch, which is why I started this project
- [ZipZipPipe](https://space.bilibili.com/4168597), [上善无形](https://space.bilibili.com/4456176): original characters
- [lmy414/ai-chan-sheets](https://github.com/lmy414/ai-chan-sheets): character sheets
- [See-through](https://github.com/shitagaki-lab/see-through): separating drawings into layers
- [AIRI](https://github.com/moeru-ai/airi), [Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber): the AI companions that came before and gave me many ideas
- Claude, Gemini, GPT: help with development
