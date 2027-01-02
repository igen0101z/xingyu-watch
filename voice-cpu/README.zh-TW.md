# XingYu 本機 CPU 語音服務（`voice-cpu`）

[English](README.md)

給**沒有 Mac、也沒有獨立顯卡**的使用者提供的純 CPU 語音服務（Kokoro ONNX 合成 ＋ SenseVoice ONNX 辨識），完全獨立於 `gateway/` 之外。沒有啟用時，不會下載任何模型。

- 提供 OpenAI 相容的 API（`/v1/audio/speech`、`/v1/audio/transcriptions`、`/v1/models`）與聲音清單（`/v1/voices`），Gateway 直接用現有的「OpenAI 相容語音服務」連線，不需要新增服務類型。
- 預設使用 Kokoro **fp16** 模型（檔案大小為完整版的一半，實測 CPU 速度與音質與完整版相當）。ARM 的機器（Linux 和 Docker）預設使用完整版（fp32），因為使用 fp16 時，很多句子沒有聲音。其他機器也可透過 `--variant fp32`（Windows 是 `-Variant fp32`）或 `VOICE_CPU_KOKORO_VARIANT=fp32` 改用完整版。
- 可只裝中文、只裝日文、或不裝辨識；未安裝的元件不會下載。英文不用另外裝。

---

## 模型清單、大小與授權

所有模型皆不放進 repo，安裝時從官方發布頁下載並核對 SHA-256（詳見 [`NOTICE`](NOTICE)）：

| 元件 | 模型 | 下載大小（fp16 預設） | 下載大小（fp32） | 來源 | 授權 |
|---|---|---|---|---|---|
| `asr` | SenseVoice int8（中／日／英／韓／粵） | 約 163 MB | 約 163 MB | [sherpa-onnx asr-models](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models)（上游 [FunAudioLLM/SenseVoice](https://github.com/FunAudioLLM/SenseVoice)） | [**FunASR Model License**](https://github.com/QwenAudio/SenseVoice/blob/main/MODEL_LICENSE.md)（非開源授權；可商用，須標明作者和出處、保留模型名稱）。一起下載的 [Silero VAD](https://github.com/snakers4/silero-vad)（不到 1 MB，避免把雜音聽成字）是 MIT |
| `zh` | Kokoro v1.1-zh（100 個中文聲音，預設 `zf_001`） | 約 217 MB | 約 379 MB | [kokoro-onnx model-files-v1.1](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.1)（`config.json` 來自 [Hugging Face](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh)） | Apache-2.0 |
| `ja` | Kokoro v1.0（5 個日文聲音，預設 `jf_alpha`；英文聲音也在這裡，預設 `af_heart`） | 約 192 MB | 約 354 MB | [kokoro-onnx model-files-v1.1](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.1) | Apache-2.0 |

英文單字的發音來自 eSpeak NG 和 phonemizer（**GPL-3.0**）。它們和其他 Python 套件一起從 PyPI 下載，不在這個 repo 裡。自己使用沒有限制；要散布已經裝好的映像檔時，須遵守 GPL-3.0。

三項全裝（fp16）合計約 **572 MB**（ARM 使用 fp32，約 896 MB），另外需要 Python 套件（下載約 160 MB，安裝後約 600～660 MB）。

---

## 安裝與移除

### 方式一：Windows

在 repo 根目錄執行，會先列出下載大小與授權，再詢問要裝哪些。

```powershell
powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1

# 或直接指定元件（例如只裝辨識＋中文）
powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1 -Components asr,zh -Yes

# 完整移除（刪除模型與虛擬環境；Gateway 正在用的話，會設回「不使用語音」）
powershell -ExecutionPolicy Bypass -File .\voice-cpu\uninstall.ps1
```

安裝、變更或移除之前，請先關閉 Gateway。裝好之後，`start-windows.bat` 會同時啟動 Gateway 和語音服務，關閉視窗時兩個都會停止。語音服務無法啟動時，原因寫在 `voice-cpu\voice.log`。

語音套件需要 Microsoft Visual C++ 可轉散發套件。電腦沒有或版本太舊時，安裝程式會從微軟下載（約 19 MB），Windows 會詢問是否允許。其他程式也會用到，所以 `uninstall.ps1` 不會移除它。

### 方式二：Linux／Proxmox VE LXC

請以 root 執行，會安裝成開機自動啟動的服務。不是 root 時，請先安裝 `python3-venv`；安裝後會顯示手動啟動的指令。

```bash
cd voice-cpu
# 互動式安裝（會先列出下載大小與授權，由你挑選要裝哪些）
./install.sh

# 或直接指定元件（例如只裝辨識＋中文）
./install.sh --components asr,zh --yes

# Gateway 在別台機器時，要讓它連得到
./install.sh --host 0.0.0.0

# 完整移除（停止服務、刪乾淨模型與虛擬環境；Gateway 正在用的話，會設回「不使用語音」並重新啟動）
./uninstall.sh
```

語音套件最新只支援到 Python 3.12，所以安裝程式會下載 3.12，只放在這個資料夾裡，不影響系統原有的。
設定都在 `voice-cpu/.env`，再次安裝時會沿用精度、位址、埠號和模型的資料夾。改完執行 `systemctl restart watchbot-voice-cpu`；手動啟動的，請關閉後再啟動一次。

### 方式三：Docker Compose（repo 根目錄）

```bash
# 只啟動 Gateway：不下載任何語音模型，只有文字對話
docker compose up -d

# 加上本機語音：第一次啟動會下載模型
docker compose --profile voice-cpu up -d

# 移除語音，Gateway 會繼續執行
docker compose --profile voice-cpu rm -sf voice-cpu

# 再刪除已下載的模型（`xingyu-watch` 是資料夾的名稱）
docker volume rm xingyu-watch_voice-cpu-models
```

只要一種語言時，在 repo 根目錄的 `.env` 加上 `VOICE_CPU_COMPONENTS=asr,zh`（可選 `asr`、`zh`、`ja`）。
語音服務只有 Gateway 的容器連得到，不會開放給區網。

---

## Gateway 連線設定

Gateway 和語音服務在同一台主機時，控制台的「設定 → 語音」會自動找到。其他情況，選擇「OpenAI 相容語音服務」並填寫：
- **ASR / TTS 伺服器位址**：同一台機器填 `http://127.0.0.1:18766/v1`；用 Docker Compose 填 `http://voice-cpu:18766/v1`
- **ASR 模型**：`sensevoice-small-int8`（或留空）
- **TTS 模型**：`tts-1`（或留空）
- **聲線設定檔聲音名稱**（控制台的「設定 → 聲線」，每種語言各選一個）：
  - 中文：可從 `/v1/voices` 挑選（例如 `zf_001`、`zf_002`…），留空預設 `zf_001`
  - 日文：可從 `/v1/voices` 挑選（`jf_alpha`、`jf_gongitsune`、`jf_nezumi`、`jf_tebukuro`、`jm_kumo`），留空預設 `jf_alpha`
  - 英文：可從 `/v1/voices` 挑選（例如 `af_heart`），留空預設 `af_heart`

---

## 怎麼唸

`app/phonemes.py` 把文字轉成 Kokoro 看得懂的發音，補上語音套件原本會漏掉或唸錯的部分：句子裡的英文、時間（`12:30`）、大數字（`1,234`）、`%`、`°C`、「兩點」、日文的「四時」「十分」「一人」等。發現唸錯時，在這裡加規則，並在 `tests/test_phonemes.py` 加上正確的唸法。

## 執行測試（不需下載模型）

```bash
cd voice-cpu
pip install -r requirements.txt pytest httpx
pytest tests/ -q
```
