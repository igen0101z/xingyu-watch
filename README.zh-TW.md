<p align="center">
<img src="docs/images/banner.png" alt="星語 XingYu：看時間，順便聊兩句。七支手錶排成一排，每支上面有一個角色" width="100%">
</p>

<p align="center">手錶上的 AI 語音小助手</p>

<p align="center"><sub>Beta 測試中 🌱 遇到問題歡迎<a href="https://github.com/igen0101z/xingyu-watch/issues">回報</a></sub></p>

<p align="center"><a href="README.md">English</a> · <b>中文</b></p>

<div align="center">
<table>
<tr>
<td align="center"><img src="docs/images/talk.webp" alt="問「明天早上有什麼行程？」，角色張嘴回答，下方是字幕" width="240"><br><b>對話</b><br>輕點按鈕，開始說話</td>
<td align="center"><img src="docs/images/switch.webp" alt="長按日期開啟選單，換成另一個角色" width="240"><br><b>選擇角色</b><br>長按日期，切換角色</td>
<td align="center"><img src="docs/images/touch.webp" alt="角色看著手指，被摸頭時閉上眼睛、冒出愛心" width="240"><br><b>互動</b><br>輕點角色，觸發反應</td>
</tr>
</table>
</div>

<p align="center"><b><a href="https://igen0101z.github.io/xingyu-watch/">線上體驗</a></b><br><sub>不用安裝，對話是預先寫好的</sub></p>

## 沒有手錶，也能在瀏覽器聊天

同一個角色、同一份記憶。電腦、平板和手機都能用。

![網頁控制台的對話頁：左邊是角色清單，中間是對話，右邊是會動的角色、好感度和記憶](docs/images/chat.png)

<details>
<summary>更多截圖：第一次使用、手機</summary>

<p align="center">
<img src="docs/images/home.png" alt="第一次使用：選擇角色" width="620">
&nbsp;
<img src="docs/images/phone.png" alt="手機上的對話頁" width="190">
</p>

</details>

<sub>角色原作：[ZipZipPipe](https://space.bilibili.com/4168597)（[「AI娘化」系列](https://www.pixiv.net/artworks/148186519)）；大肥魚的原型是[上善无形](https://space.bilibili.com/4456176)的鯨魚娘；設定圖：[lmy414/ai-chan-sheets](https://github.com/lmy414/ai-chan-sheets)。經拆層與修改。這一頁的圖片採用 [CC BY-NC-SA 4.0](docs/images/NOTICE.md)，不得商用。本專案是個人作品，與各 AI 公司無關。</sub>

## 功能

- **會動的角色**：會眨眼、看向你、跟著聲音張嘴。附七個角色模板，也可以自己建立角色、匯入立繪。
- **自由選擇模型**：本機的 Ollama、LM Studio、oMLX、llama.cpp、vLLM、SGLang，或雲端的 Gemini、Claude、DeepSeek、Grok、GLM、OpenAI、OpenRouter 和其他相容的服務。Gemini Live 和 Meta Muse 為 Beta。
- **網路搜尋**：有些模型有內建的搜尋，其他模型可以使用 Tavily 或自行架設的 SearXNG。
- **三種語言，自己的聲音**：說中文、日語或英語，字幕可以是另一種語言。聲音可以用一段錄音複製、用文字描述，或使用內建的。
- **長期記憶和工具**：自動整理值得記住的事，隨時可以查看、修改和刪除。對話紀錄保留每個角色最近的 120 則。也能連接 Google 日曆、Home Assistant 和其他 MCP 工具。

## 運作方式

```mermaid
flowchart LR
    subgraph devices["使用的裝置"]
        direction TB
        watch["手錶 App<br/>Wear OS，Kotlin"]
        web["網頁控制台<br/>電腦、平板、手機"]
        watch ~~~ web
    end
    subgraph home["自己的主機"]
        direction TB
        gateway["Gateway<br/>Python，FastAPI"]
        data[("對話、記憶、設定<br/>SQLite、JSON")]
        gateway --- data
    end
    subgraph services["自己選擇的服務"]
        direction TB
        llm["對話模型<br/>本機或雲端"]
        voice["語音服務（選用）<br/>辨識與合成"]
        tools["MCP 工具（選用）"]
        llm ~~~ voice ~~~ tools
    end
    devices <-->|WebSocket| home
    home --> services
```

## 安裝

需要一台電腦、NAS 或小主機，和一個對話模型（雲端服務的 API Key，或自己架設的本機模型）。Gateway 不需要顯示卡，語音和手錶都是選用的。

| 裝在哪裡 | 建議的方式 |
|---|---|
| NAS、小主機、Mac | Docker，步驟如下 |
| Windows 電腦 | [Windows 安裝程式](docs/INSTALL.zh-TW.md#windows)，不需要 Docker 和 Python |
| Debian、Ubuntu | Docker，或[安裝成系統服務](docs/INSTALL.zh-TW.md#debianubuntu) |

```bash
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch
docker compose up -d
docker compose logs watchbot-gateway
```

1. 在紀錄裡找到存取金鑰，開啟 `http://<主機 IP>:18765` 登入。
2. 選擇是否下載立繪（採用另外的授權），再選擇角色。
3. 到「設定 → 對話模型」輸入 API Key 或本機模型的位址，並選擇模型。

| 接下來 | |
|---|---|
| [加上語音](docs/INSTALL.zh-TW.md#語音) | 沒有顯示卡也能使用 |
| [加上網路搜尋](docs/INSTALL.zh-TW.md#網路搜尋) | 給沒有內建搜尋的模型使用 |
| [連接手錶](docs/INSTALL.zh-TW.md#手錶) | Wear OS 3 以上的圓形手錶。在 Galaxy Watch 8，以及 Wear OS 3、4、6 的模擬器上試過 |
| [從外面連線、忘記金鑰](docs/INSTALL.zh-TW.md#存取金鑰和安全性) | HTTPS、VPN、重新產生金鑰 |

## 隱私

星語沒有自己的雲端，也不收集使用資料。對話、記憶和 API Key 都存放在自己的主機，只有對話需要的內容會送到你設定的服務。詳細內容見[隱私與資料流向說明](docs/PRIVACY.zh-TW.md)，回報漏洞的方式見 [SECURITY.md](SECURITY.md#安全性)。

## 開發

需要 Python 3.14。

```bash
cd gateway
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest tests -q -n 4
```

| 資料夾 | 內容 |
|---|---|
| `gateway/app/` | Gateway（Python）：對話引擎、語音、記憶、工具、登入 |
| `gateway/static/console/` | 網頁控制台（Vue，不需要編譯） |
| `wear-app/` | 手錶 App（Kotlin），測試用 `./gradlew testDebugUnitTest` |
| `voice-cpu/` | 只靠 CPU 的語音服務 |

`tests/ui` 會在 Chrome 裡測試控制台，沒有 Chrome 時會略過。

## 目前的限制

- **自己的立繪需要手動調整**：匯入 See-through 的 `.psd` 之後，立繪工坊可以調整位置和動態效果，但還無法修補沒有拆好的部件、新增單一圖層，或設定開心時瞇起的眼睛。附的七個立繪都已經調整過。

## Roadmap

想做的方向，不保證時間。

- 群組對話：和多個角色一起聊天
- 手機 App：不必另外架設 Gateway 也能使用
- 支援 watchOS

## 授權

- **程式：[MIT](LICENSE)**。內含的第三方程式和字型各自採用原本的授權，見 `gateway/static/vendor/`、`gateway/app/muse_sdk/NOTICE`、`voice-cpu/NOTICE` 和 `wear-app/NOTICE`。
- **角色立繪和這一頁的圖片：[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)，不得商用。** 立繪放在另一個 repo [`xingyu-watch-art`](https://github.com/igen0101z/xingyu-watch-art)，作者和修改內容見其中的 NOTICE。

角色是同人創作，和 OpenAI、Google、Anthropic、DeepSeek、xAI、阿里巴巴、智譜、Meta 等公司無關，也未經這些公司認可。角色身上的標誌屬於各公司。

## 致謝

- [@AkemoriAkane](https://x.com/AkemoriAkane/status/2130243002304196878)：在手錶上放一個會動的角色，是我開始做這個專案的動機
- [ZipZipPipe](https://space.bilibili.com/4168597)、[上善无形](https://space.bilibili.com/4456176)：角色原作
- [lmy414/ai-chan-sheets](https://github.com/lmy414/ai-chan-sheets)：角色設定圖
- [See-through](https://github.com/shitagaki-lab/see-through)：拆圖工具
- [AIRI](https://github.com/moeru-ai/airi)、[Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber)：AI 夥伴的前輩，帶來許多靈感
- Claude、Gemini、GPT：輔助開發
