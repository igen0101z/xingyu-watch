# 安裝說明

[English](INSTALL.md) · [回到 README](../README.zh-TW.md)

- [Docker](#docker)
- [不使用 Docker](#不使用-docker)
- [角色和模型](#角色和模型)
- [語音](#語音)
- [網路搜尋](#網路搜尋)
- [手錶](#手錶)
- [存取金鑰和安全性](#存取金鑰和安全性)
- [更新](#更新)
- [Meta Muse（Beta）](#meta-musebeta)

## Docker

```bash
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch
docker compose up -d
docker compose logs watchbot-gateway
```

第一次啟動時，紀錄裡會有一組存取金鑰。開啟 `http://<主機 IP>:18765`，用這組金鑰登入，接著可以設定好記的密碼。

## 不使用 Docker

### Debian、Ubuntu

以 root 執行，會安裝成開機自動啟動的服務，並顯示存取金鑰。Python 會另外下載（約 50 MB），只放在這個資料夾裡，不影響系統原有的。

```bash
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch/gateway
bash deploy/install-lxc.sh
```

### Windows

需要 [Git](https://git-scm.com/downloads/win)。Python 會自動下載（約 40 MB），只放在這個資料夾裡，不影響電腦上原有的。

```powershell
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch
.\start-windows.bat
```

準備好之後，瀏覽器會自動開啟控制台。之後要啟動時，按兩下 `xingyu-watch` 資料夾裡的 `start-windows.bat`。要讓手錶和其他裝置連線，請到「設定 → 手錶與外網」產生存取金鑰。

- 第一次啟動時，Windows 防火牆會詢問是否允許 Python 連線。要讓手錶或其他裝置連線，請選擇「允許」。
- 使用時請保持視窗開啟，關閉後 Gateway 就會停止。
- 需要不用顯示卡的語音時，請[加裝 `voice-cpu`](#語音)，它會跟著 Gateway 一起啟動和停止。

## 角色和模型

第一次開啟時，會先詢問是否下載立繪（採用另外的授權，略過也能使用），接著選擇角色。

接著到「設定 → 對話模型」輸入 API Key 或本機模型的位址，從清單選擇模型，再點選「測試連線」。

> 使用 Docker，而模型（例如 Ollama）在同一台主機上時，位址要填 `host.docker.internal`，不是 `127.0.0.1`；新增模型時會自動填好。Linux 還要讓模型服務接受其他裝置的連線，例如 Ollama 要設定 `OLLAMA_HOST=0.0.0.0`。

## 語音

未設定時仍可使用文字聊天。Gemini Live 不需要另外的語音服務。

| 服務 | 適合 | 聲音複製 |
|---|---|---|
| `voice-cpu` | 沒有 Mac 也沒有顯示卡 | 不支援，使用內建的聲音 |
| oMLX | Apple 晶片的 Mac | 支援 |
| vLLM-Omni | NVIDIA 顯示卡（目前只測過內建聲音） | 支援 |
| SGLang-Omni | NVIDIA 顯示卡（尚未在實機測試） | 支援 |
| OpenAI 相容的雲端服務 | 不想自己架設 | 不支援 |

vLLM-Omni 和 SGLang-Omni 的每個伺服器只執行一個模型，填寫它執行的那一個即可。聲線需要其他模型的角色，會改用這個模型的聲音。

**加裝 `voice-cpu`**：依 Gateway 的安裝方式，在 `xingyu-watch` 資料夾執行對應的指令。會下載約 572 MB 的模型（ARM 約 900 MB）和約 160 MB 的套件。其中 SenseVoice 模型不是開源授權，eSpeak NG 採用 GPL-3.0，見 [`NOTICE`](../voice-cpu/NOTICE)。

| 安裝方式 | 指令 |
|---|---|
| Docker | `docker compose --profile voice-cpu up -d`。容器啟動後才會下載模型，進度用 `docker compose logs -f voice-cpu` 查看 |
| Windows | `powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1`，完成後關閉 Gateway 再重新啟動。電腦沒有 Microsoft Visual C++ 可轉散發套件（約 19 MB）時會一併安裝，Windows 會詢問是否允許 |
| Debian、Ubuntu | `cd voice-cpu`，再以 root 執行 `./install.sh` |

再到「設定 → 語音」選擇「Gateway 主機（CPU）」，點選「設為主要語音」並儲存。其他選項和移除的方式見 [`voice-cpu`](../voice-cpu/README.zh-TW.md)。

> 瀏覽器只允許在 HTTPS 或 `localhost` 使用麥克風。要從其他裝置用語音聊天，請先設定 HTTPS，或使用手錶。

## 網路搜尋

Gemini、Claude、DeepSeek 和 Grok 有內建的搜尋。其他模型要搜尋時，請到「設定 → 網路搜尋」選擇服務。所有模型共用這個服務，每個模型可以分別選擇使用它、使用內建的搜尋，或關閉。

| 服務 | 需要準備 |
|---|---|
| [Tavily](https://www.tavily.com) | 雲端服務，有免費額度。在 [app.tavily.com](https://app.tavily.com) 取得 API Key |
| [SearXNG](https://github.com/searxng/searxng) | 自行架設，不需要 API Key。用 Docker 安裝 Gateway 時，可以照下面加裝。使用現有的 SearXNG 時，請填寫它的網址，並在 `settings.yml` 的 `search.formats` 加入 `json` |

使用 OpenAI、OpenRouter 或其他相容服務的模型，預設為「關閉」。要搜尋時，請在同一頁的「各模型的搜尋方式」變更。

**加裝 SearXNG（用 Docker 安裝 Gateway 時）**：在 `xingyu-watch` 資料夾執行，會從 Docker Hub 下載約 104 MB。SearXNG 是另外的程式，採用 AGPL-3.0。

```bash
docker compose --profile searxng up -d
```

再到「設定 → 網路搜尋」選擇「SearXNG」，點選「自動偵測」並儲存。網址欄已填寫其他網址時，請先清空，才會顯示「自動偵測」。SearXNG 不會對區域網路開放，只有這個專案的容器能連線。

要移除時，執行 `docker compose --profile searxng rm -sf searxng`，再到控制台選擇其他服務或「不使用」。

## 手錶

需要**圓形**的 Wear OS 手錶，最低 Wear OS 3（API 30）。目前在 Galaxy Watch 8，以及 Wear OS 3、4、6 的模擬器上試過。

1. 從[最新的 Release](https://github.com/igen0101z/xingyu-watch/releases/latest) 下載 `xingyu-watch.apk`，再下載 [adb](https://developer.android.com/tools/releases/platform-tools)（Android SDK Platform-Tools）。將 adb 解壓縮，並把 APK 放在同一個資料夾。
2. 在手錶的「設定 → 關於手錶 → 軟體資訊」連點「軟體版本」7 次，再到「開發人員選項」開啟「ADB 偵錯」和「無線偵錯」。
3. 在 adb 的資料夾開啟終端機並安裝。`adb pair` 的位址、埠號和配對碼在「無線偵錯 → 配對新裝置」，`adb connect` 的位址和埠號在「無線偵錯」的頁面。在 Windows PowerShell，`adb` 請改成 `.\adb`；在 macOS、Linux 請改成 `./adb`。Wear OS 3 的手錶顯示的可能是「Debug over Wi-Fi」（透過 Wi-Fi 偵錯），沒有配對碼：請略過 `adb pair`，直接用上面顯示的位址執行 `adb connect`。

   ```bash
   adb pair <手錶 IP:配對埠號>
   adb connect <手錶 IP:連線埠號>
   adb -s <手錶 IP:連線埠號> install -r xingyu-watch.apk
   ```

4. 在控制台的「設定 → 手錶與外網」點選「連接手錶」。
5. 在手錶開啟「星語」，點選「開始配對」並輸入控制台顯示的位址，再把手錶上的 6 位數輸入到控制台。

裝好之後，可以關閉「無線偵錯」。

**用 Android 手機安裝，不用 adb**：在手機下載 `xingyu-watch.apk`，做完第 2 步，再用 [Wear Installer 2](https://play.google.com/store/apps/details?id=org.freepoc.wearinstaller2) 安裝（選「Custom APK」）。和手錶連線的方法請看它的[說明頁](https://freepoc.org/wear-installer-2-help-page/)，裝好後從第 4 步繼續。Wear Installer 2 是其他開發者的 App。

### 自己編譯

只有想修改手錶 App 時才需要。請先安裝 [Android Studio](https://developer.android.com/studio)（JDK 17 以上、Android SDK 36），再用下面的做法取代第 1 步和第 3 步，在 `xingyu-watch` 資料夾執行。

Windows：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\deploy-watch.ps1 -PairAddress <手錶 IP:配對埠號> -PairCode <配對碼> -WatchAddress <手錶 IP:連線埠號>
```

macOS、Linux（請先設定 `JAVA_HOME` 和 `ANDROID_HOME`；`adb` 在 Android SDK 的 `platform-tools` 資料夾）：

```bash
cd wear-app
./gradlew assembleDebug
adb pair <手錶 IP:配對埠號>
adb connect <手錶 IP:連線埠號>
adb -s <手錶 IP:連線埠號> install -r app/build/outputs/apk/debug/app-debug.apk
```

自己編譯的和 Release 的簽章不同。要換成另一種時，請先從手錶移除 App，並重新配對。

### 手錶上的操作

| 動作 | 作用 |
|---|---|
| 點一下或按住下方的圓形按鈕 | 說話；播放時點一下會停止 |
| 長按 10 點鐘的日期 | 切換角色 |
| 長按 2 點鐘的電量 | 切換語言 |
| 點一下 12 點鐘的時間 | 設定 |
| 點一下或長按角色 | 摸頭 |

## 存取金鑰和安全性

- 尚未設定存取金鑰時，只接受同一台主機的連線。主機沒有瀏覽器時，先在自己的電腦執行 `ssh -L 18765:127.0.0.1:18765 <主機>`，再開啟 `http://localhost:18765`。
- **使用反向代理前，請先設定存取金鑰。** 代理和 Gateway 在同一台主機時，沒有金鑰的話，從外面連進來的人可能會被當成主機本身，不用登入就能使用。Windows 安裝後預設沒有金鑰。
- 想自己決定金鑰時，在 `.env` 設定 `WATCHBOT_ACCESS_TOKEN`（Docker 放在根目錄，其他方式放在 `gateway/`）。
- 在控制台更換金鑰後，`.env` 裡原本的金鑰就會失效，重新啟動後也一樣。
- **忘記密碼**：改用存取金鑰登入，再到「設定 → 手錶與外網」設定新的密碼。
- **忘記金鑰**：查看 `gateway/data/runtime_config.json` 的 `watchbot_access_token`；沒有這個檔案或這一項，或是那組金鑰無法登入時，查看 `.env`（Docker 在根目錄，其他方式在 `gateway/`）。也可以在 `.env` 設定一組新的 `WATCHBOT_ACCESS_TOKEN`，再重新啟動 Gateway（Docker 執行 `docker compose up -d`）。
- 從外面連線時，請使用 HTTPS 的反向代理或 VPN，不要直接開放埠號。手錶要填最終的網址，因為它不會跟著轉址。
- 在區域網路內用 `http://`、`ws://` 連線時沒有加密，同一個網路的人可能看得到對話和存取金鑰。無法信任所在的網路時，請改用 HTTPS 或 VPN。
- 本機的 MCP 伺服器會在主機上執行指令，所以預設無法從網頁新增或修改。需要時在 `.env` 設定 `WATCHBOT_ALLOW_WEB_STDIO_MCP=1`，完成後改回 `0`。每次變更後都要重新啟動 Gateway（Docker 執行 `docker compose up -d`）。
- 回報漏洞的方式見 [SECURITY.md](../SECURITY.md#安全性)。

## 更新

有新版本時，會顯示在網頁控制台的「設定 → 關於」，但不會自動更新。

對話、記憶和設定都在 `gateway/data/`，自己設定的金鑰在 `.env`。更新前請先停止 Gateway，再備份這兩個。

| 安裝方式 | 在 `xingyu-watch` 資料夾執行 |
|---|---|
| Docker | `git pull`，再執行 `docker compose up -d --build`（有加裝 `voice-cpu` 時，在 `up` 前面加上 `--profile voice-cpu`；有加裝 SearXNG 時，加上 `--profile searxng`） |
| Debian、Ubuntu | 以 root 執行 `git pull`，再執行 `bash gateway/deploy/install-lxc.sh`（有加裝 `voice-cpu` 時，再執行 `systemctl restart watchbot-voice-cpu`） |
| Windows | 關閉 Gateway，執行 `git pull`，再用 `start-windows.bat` 啟動（`voice-cpu` 會一起更新） |
| 手錶 | 下載新的 `xingyu-watch.apk`，照[手錶](#手錶)的第 3 步重新安裝。不用和控制台重新配對。自己編譯的請重新編譯並安裝 |

SearXNG 要另外更新：執行 `docker compose --profile searxng pull searxng`，再執行 `docker compose --profile searxng up -d`。搜尋不到任何結果時，也請先更新。

不使用 Docker、從 0.9.1 以前（含）的版本更新時，會換成新的 Python。Windows 防火牆會再詢問一次，請選擇「允許」；自己安裝在 `gateway/.venv` 的套件要重新安裝。更新後無法啟動時，請確認網路，再照上表更新一次。

在 Debian 或 Ubuntu 用 0.9.0 以前（含）的版本加裝 `voice-cpu` 的，請再執行一次[語音](#語音)的安裝指令，選擇和之前一樣的項目，會補上一個小模型（0.6 MB），雜音較不會被當成說話。Docker 會自動下載。

## Meta Muse（Beta）

可以在手錶上和自己 Muse App 裡的分身對話，人設、記憶和工具由 Muse App 管理。

需要一台有藍牙的 Linux 裝置（例如樹莓派）和自己的 [SDK Token](https://gadgets.muse.ai/settings/sdk-tokens)。把 `scripts/muse-pair-linux.sh` 複製到這台裝置，執行 `bash muse-pair-linux.sh` 配對一次，再把產生的 `muse_pairing_bundle.json` 匯入控制台。

> 請不要使用已經裝了 Muse Gadget 的裝置：腳本會重新配對、停用原本的服務，並清除原本的配對資料。

- 依照 Meta 的[使用條款](https://gadgets.muse.ai/sdk-terms)，SDK Token 僅限自己的帳號和非商業用途。請不要分享 Token 或配對產生的檔案。
- 這並非正式受支援的產品，隨時可能變動或停止提供。本專案與 Meta 無關，也未經 Meta 認可。
- 在控制台清除配對後，請同時到手機的 Muse App → Settings → Devices 移除裝置。
