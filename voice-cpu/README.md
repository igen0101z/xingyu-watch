# XingYu speech service for the CPU (`voice-cpu`)

[中文](README.zh-TW.md)

Speech for hosts with **no Mac and no graphics card**, running entirely on the CPU: Kokoro ONNX for synthesis and SenseVoice ONNX for recognition. It is separate from `gateway/`, and no models are downloaded unless you enable it.

- It has an OpenAI-compatible API (`/v1/audio/speech`, `/v1/audio/transcriptions`, `/v1/models`) and a list of voices (`/v1/voices`).
- It uses the **fp16** Kokoro models by default. They are half the size of the full ones, and on a CPU they were as fast and sounded as good in our tests. On ARM (Linux and Docker) the full ones (fp32) are the default, because many sentences have no sound with fp16 there. To use the full models elsewhere, pass `--variant fp32` (`-Variant fp32` on Windows) or set `VOICE_CPU_KOKORO_VARIANT=fp32`.
- You can install only Chinese, only Japanese, or leave out recognition. Components you do not choose are not downloaded.

---

## Models, sizes and licenses

No models are stored in this repo. They are downloaded from their official release pages during installation and checked against their SHA-256. See [`NOTICE`](NOTICE).

| Component | Model | Download (fp16, default) | Download (fp32) | Source | License |
|---|---|---|---|---|---|
| `asr` | SenseVoice int8 (Chinese, Japanese, English, Korean, Cantonese) | about 163 MB | about 163 MB | [sherpa-onnx asr-models](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models), from [FunAudioLLM/SenseVoice](https://github.com/FunAudioLLM/SenseVoice) | [**FunASR Model License**](https://github.com/QwenAudio/SenseVoice/blob/main/MODEL_LICENSE.md) (not open source; commercial use is allowed, but you must credit the authors and source and keep the model name). [Silero VAD](https://github.com/snakers4/silero-vad), less than 1 MB, comes with it so that noise is not taken for a word: MIT |
| `zh` | Kokoro v1.1-zh (100 Chinese voices, `zf_001` by default) | about 217 MB | about 379 MB | [kokoro-onnx model-files-v1.1](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.1), with `config.json` from [Hugging Face](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh) | Apache-2.0 |
| `ja` | Kokoro v1.0 (5 Japanese voices, `jf_alpha` by default; also the English voices, `af_heart` by default) | about 192 MB | about 354 MB | [kokoro-onnx model-files-v1.1](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.1) | Apache-2.0 |

The pronunciation of English words comes from eSpeak NG and phonemizer (**GPL-3.0**). They are downloaded from PyPI with the other Python packages and are not part of this repo. There are no restrictions on using them yourself, but if you distribute an image with them installed, you must comply with GPL-3.0.

All three components (fp16) are about **572 MB** in total, or 896 MB on ARM (fp32). The Python packages are about 160 MB more to download and take up 600 to 660 MB once installed.

---

## Install and remove

### Option 1: Windows

Run this in the root of the repo. It lists the sizes and licenses, and asks what to install.

```powershell
powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1

# Or choose the components directly, such as recognition and Chinese only
powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1 -Components asr,zh -Yes

# Remove everything: the models and the virtual environment.
# If the Gateway was using it, it goes back to text only
powershell -ExecutionPolicy Bypass -File .\voice-cpu\uninstall.ps1
```

Close the Gateway before you install, change or remove it. After that, `start-windows.bat` starts the speech service together with the Gateway, and closing the window stops both. If the speech service does not start, the reason is in `voice-cpu\voice.log`.

The speech packages need the Microsoft Visual C++ Runtime. If the computer does not have it, or has an old one, the installer downloads it from Microsoft (about 19 MB) and Windows asks for permission. Other programs use it as well, so `uninstall.ps1` does not remove it.

### Option 2: Linux or a Proxmox VE container

Run this as root to install a service that starts with the system. If you are not root, install `python3-venv` first; the installer then shows the command that starts the service.

```bash
cd voice-cpu
# Lists the sizes and licenses, and asks what to install
./install.sh

# Or choose the components directly, such as recognition and Chinese only
./install.sh --components asr,zh --yes

# If the Gateway is on another host, let it connect
./install.sh --host 0.0.0.0

# Remove everything: the service, the models and the virtual environment.
# If the Gateway was using it, it goes back to text only and restarts
./uninstall.sh
```

The speech packages support Python up to 3.12, so the installer downloads Python 3.12 into this folder. The one of the system stays as it is.
The settings are in `voice-cpu/.env`, and installing again keeps the precision, address, port and the folder of the models. After changing them, run `systemctl restart watchbot-voice-cpu`, or restart the service yourself if you started it by hand.

### Option 3: Docker Compose (in the root of the repo)

```bash
# Only the Gateway: text chat, no speech models
docker compose up -d

# With speech on the CPU: downloads the models the first time
docker compose --profile voice-cpu up -d

# Remove the speech service. The Gateway keeps running
docker compose --profile voice-cpu rm -sf voice-cpu

# Then delete the downloaded models (`xingyu-watch` is the name of the folder)
docker volume rm xingyu-watch_voice-cpu-models
```

For fewer languages, add `VOICE_CPU_COMPONENTS=asr,zh` to `.env` in the root of the repo (choose from `asr`, `zh` and `ja`).
Only the Gateway's container can reach the speech service. It is not open to your network.

---

## Connecting the Gateway

If both run on the same host, **Settings → Speech** in the console finds the service by itself. Otherwise, choose **OpenAI-compatible speech service** and enter:

- **Server URLs** (recognition and synthesis): `http://127.0.0.1:18766/v1` on the same host, or `http://voice-cpu:18766/v1` with Docker Compose
- **Recognition model**: `sensevoice-small-int8`, or leave it empty
- **Synthesis model**: `tts-1`, or leave it empty

Choose the voices in **Settings → Voices**, one for each language. `/v1/voices` lists them all:

- Chinese: `zf_001`, `zf_002` and so on. `zf_001` if empty
- Japanese: `jf_alpha`, `jf_gongitsune`, `jf_nezumi`, `jf_tebukuro` or `jm_kumo`. `jf_alpha` if empty
- English: `af_heart` and others. `af_heart` if empty

---

## Pronunciation

`app/phonemes.py` turns text into the sounds that Kokoro reads. It fills in what the speech packages leave out or read wrong: English inside a sentence, times (`12:30`), large numbers (`1,234`), `%`, `°C`, 「兩點」 in Chinese, and 「四時」, 「十分」 and 「一人」 in Japanese. If you find a mistake, add a rule there and the correct reading to `tests/test_phonemes.py`.

## Running the tests (no models needed)

```bash
cd voice-cpu
pip install -r requirements.txt pytest httpx
pytest tests/ -q
```
