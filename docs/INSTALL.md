# Installation guide

[中文](INSTALL.zh-TW.md) · [Back to README](../README.md)

- [Docker](#docker)
- [Without Docker](#without-docker)
- [Character and model](#character-and-model)
- [Speech](#speech)
- [Web search](#web-search)
- [Watch](#watch)
- [Access key and security](#access-key-and-security)
- [Updating](#updating)
- [Meta Muse (beta)](#meta-muse-beta)

## Docker

```bash
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch
docker compose up -d
docker compose logs watchbot-gateway
```

On the first start, the logs show an access key. Open `http://<host IP>:18765` and sign in with it. You can then set a password that is easier to remember.

## Without Docker

### Debian, Ubuntu

Run as root. This installs a service that starts with the system, and shows the access key. Python is downloaded into this folder (about 50 MB). The one of the system stays as it is.

```bash
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch/gateway
bash deploy/install-lxc.sh
```

### Windows

Requires [Git](https://git-scm.com/downloads/win). Python is downloaded automatically into this folder (about 40 MB). One that is already on the computer stays as it is.

```powershell
git clone https://github.com/igen0101z/xingyu-watch.git
cd xingyu-watch
.\start-windows.bat
```

The console opens in the browser when it is ready. Next time, double-click `start-windows.bat` in the `xingyu-watch` folder. To connect a watch or other devices, generate an access key in **Settings → Watch & network**.

- On the first start, Windows Firewall asks whether to allow Python. To connect a watch or other devices, choose **Allow**.
- Keep the window open. Closing it stops the Gateway.
- For speech without a graphics card, [add `voice-cpu`](#speech). It starts and stops together with the Gateway.

## Character and model

The first time you open the console, it asks whether to download the avatars. They have their own license, and you can skip them. Then you choose a character.

Then go to **Settings → Chat models**, enter an API key or the address of your local model, choose a model from the list, and select **Test connection**.

> With Docker and a model on the same host (such as Ollama), the address has to be `host.docker.internal`, not `127.0.0.1`. New models get it automatically. On Linux, the model service also has to accept connections from other devices. For Ollama, set `OLLAMA_HOST=0.0.0.0`.

## Speech

You can chat by text without it. Gemini Live does not need a separate speech service.

| Service | For | Voice cloning |
|---|---|---|
| `voice-cpu` | No Mac and no graphics card | No, built-in voices only |
| oMLX | Macs with Apple silicon | Yes |
| vLLM-Omni | NVIDIA graphics cards (only the built-in voices have been tested) | Yes |
| SGLang-Omni | NVIDIA graphics cards (not yet tested on real hardware) | Yes |
| OpenAI-compatible cloud services | Not hosting it yourself | No |

A vLLM-Omni or SGLang-Omni server runs one model. Enter only the one it runs. Characters whose voice needs another model use that one instead.

**Adding `voice-cpu`**: run the command for the way you installed the Gateway, in the `xingyu-watch` folder. It downloads about 572 MB of models (about 900 MB on ARM) and 160 MB of packages. The SenseVoice model is not under an open-source license, and eSpeak NG is under GPL-3.0. See [`NOTICE`](../voice-cpu/NOTICE).

| Installed with | Command |
|---|---|
| Docker | `docker compose --profile voice-cpu up -d`. The models are downloaded after the container starts; follow it with `docker compose logs -f voice-cpu` |
| Windows | `powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1`, then close the Gateway and start it again. If the computer does not have the Microsoft Visual C++ Runtime (about 19 MB), it is installed too, and Windows asks for permission |
| Debian, Ubuntu | `cd voice-cpu`, then `./install.sh` as root |

Then go to **Settings → Speech**, choose **The Gateway’s host (CPU)**, select **Use as main service** and save. For other options and how to remove it, see [`voice-cpu`](../voice-cpu/README.md).

> Browsers only allow the microphone over HTTPS or on `localhost`. To talk from another device, set up HTTPS first, or use the watch.

## Web search

Gemini, Claude, DeepSeek and Grok can search by themselves. For other models, choose a service in **Settings → Web search**. All models share it, and each model can search with it, with its own search, or not at all.

| Service | What you need |
|---|---|
| [Tavily](https://www.tavily.com) | A cloud service with a free plan. Get an API key at [app.tavily.com](https://app.tavily.com) |
| [SearXNG](https://github.com/searxng/searxng) | Your own server, without an API key. If the Gateway runs in Docker, you can add one as shown below. To use one you already have, enter its address and add `json` to `search.formats` in its `settings.yml` |

Models from OpenAI, OpenRouter and other compatible services are set to **Off** by default. To let them search, change this under **How each model searches** on the same page.

**Adding SearXNG when the Gateway runs in Docker**: run this in the `xingyu-watch` folder. It downloads about 104 MB from Docker Hub. SearXNG is a separate program under AGPL-3.0.

```bash
docker compose --profile searxng up -d
```

Then go to **Settings → Web search**, choose **SearXNG**, select **Detect** and save. If there is another address in the field, clear it first: **Detect** is only shown while it is empty. SearXNG is not open to your network: only the containers of this project can reach it.

To remove it, run `docker compose --profile searxng rm -sf searxng` and choose another service or **None** in the console.

## Watch

You need a **round** Wear OS watch with Wear OS 3 (API 30) or later. So far it has been tested on a Galaxy Watch 8, and in emulators with Wear OS 3, 4 and 6.

1. Download `xingyu-watch.apk` from the [latest release](https://github.com/igen0101z/xingyu-watch/releases/latest), and [adb](https://developer.android.com/tools/releases/platform-tools) (Android SDK Platform-Tools). Unzip adb and put the APK in the same folder.
2. On the watch, go to **Settings → About watch → Software information** and tap **Software version** 7 times. Then turn on **ADB debugging** and **Wireless debugging** in **Developer options**.
3. Open a terminal in the folder with adb and install the app. The address, port and code for `adb pair` are under **Wireless debugging → Pair new device**; the address and port for `adb connect` are on the **Wireless debugging** page. Type `.\adb` instead of `adb` in Windows PowerShell, and `./adb` on macOS and Linux. On Wear OS 3, the watch may show **Debug over Wi-Fi** instead of **Wireless debugging**, without a code: skip `adb pair` and use the address shown there for `adb connect`.

   ```bash
   adb pair <watch IP:pairing port>
   adb connect <watch IP:connection port>
   adb -s <watch IP:connection port> install -r xingyu-watch.apk
   ```

4. In the console, go to **Settings → Watch & network** and select **Connect watch**.
5. Open **XingYu** on the watch, choose **Pair** and enter the address shown in the console. Then type the 6-digit code from the watch into the console.

You can turn off **Wireless debugging** afterwards.

**From an Android phone, without adb**: download `xingyu-watch.apk` on the phone, do step 2, and install it with [Wear Installer 2](https://play.google.com/store/apps/details?id=org.freepoc.wearinstaller2) (**Custom APK**). Its [help page](https://freepoc.org/wear-installer-2-help-page/) shows how to connect it to the watch. Then continue with step 4. Wear Installer 2 is made by another developer.

### Build the app yourself

Only needed if you want to change the app. Install [Android Studio](https://developer.android.com/studio) first (JDK 17 or later, Android SDK 36), then use this instead of steps 1 and 3, from the `xingyu-watch` folder.

Windows:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\deploy-watch.ps1 -PairAddress <watch IP:pairing port> -PairCode <pairing code> -WatchAddress <watch IP:connection port>
```

macOS, Linux (set `JAVA_HOME` and `ANDROID_HOME` first; `adb` is in the `platform-tools` folder of the Android SDK):

```bash
cd wear-app
./gradlew assembleDebug
adb pair <watch IP:pairing port>
adb connect <watch IP:connection port>
adb -s <watch IP:connection port> install -r app/build/outputs/apk/debug/app-debug.apk
```

Your own build is signed with a different key than the release. To switch between them, uninstall the app from the watch first and pair it again.

### On the watch

| Action | Result |
|---|---|
| Tap or hold the round button at the bottom | Speak. Tap during playback to stop |
| Hold the date at 10 o’clock | Switch characters |
| Hold the battery level at 2 o’clock | Switch languages |
| Tap the time at 12 o’clock | Settings |
| Tap or hold the character | Pat on the head |

## Access key and security

- Until an access key is set, only connections from the same host are accepted. If the host has no browser, run `ssh -L 18765:127.0.0.1:18765 <host>` on your computer and open `http://localhost:18765`.
- **Set an access key before you use a reverse proxy.** When the proxy runs on the same host and there is no key, people from outside can be taken for the host itself and get in without signing in. On Windows there is no key at first.
- To choose the key yourself, set `WATCHBOT_ACCESS_TOKEN` in `.env` (in the main folder for Docker, otherwise in `gateway/`).
- Once you change the key in the console, the one in `.env` stops working, even after a restart.
- **Forgotten password**: sign in with the access key and set a new password in **Settings → Watch & network**.
- **Forgotten key**: look for `watchbot_access_token` in `gateway/data/runtime_config.json`. If it is not there, or if that key does not work, look in `.env` (in the main folder for Docker, otherwise in `gateway/`). You can also set a new `WATCHBOT_ACCESS_TOKEN` in `.env` and restart the Gateway (with Docker, run `docker compose up -d`).
- To connect from outside, use a reverse proxy with HTTPS or a VPN. Do not expose the port to the internet. Give the watch the final address: it does not follow redirects.
- Connections inside your network over `http://` and `ws://` are not encrypted: others on the same network may be able to read conversations and the access key. On a network you do not trust, use HTTPS or a VPN.
- Local MCP servers run commands on the host, so by default they cannot be added or changed from the web console. When you need to, set `WATCHBOT_ALLOW_WEB_STDIO_MCP=1` in `.env`, and set it back to `0` afterwards. Restart the Gateway after each change (with Docker, run `docker compose up -d`).
- See [SECURITY.md](../SECURITY.md) for how to report a vulnerability.

## Updating

When a newer version is available, the web console shows it under **Settings → About**. Updates are not installed automatically.

Conversations, memories and settings are in `gateway/data/`. A key that you set yourself is in `.env`. Before you update, stop the Gateway and back up both.

| Installed with | Run in the `xingyu-watch` folder |
|---|---|
| Docker | `git pull`, then `docker compose up -d --build` (before `up`, add `--profile voice-cpu` if you use `voice-cpu`, and `--profile searxng` if you use SearXNG) |
| Debian, Ubuntu | As root: `git pull`, then `bash gateway/deploy/install-lxc.sh` (with `voice-cpu`, also `systemctl restart watchbot-voice-cpu`) |
| Windows | Close the Gateway, run `git pull`, then start it again with `start-windows.bat` (this also updates `voice-cpu`) |
| Watch | Download the new `xingyu-watch.apk` and install it again as in step 3 of [Watch](#watch). You do not need to pair it with the console again. If you built the app yourself, build and install it again instead |

SearXNG is updated separately: run `docker compose --profile searxng pull searxng`, then `docker compose --profile searxng up -d`. Also do this if searches stop returning results.

Without Docker, updating from version 0.9.1 or earlier also brings a new Python. Windows Firewall then asks again: choose **Allow**. Packages that you installed in `gateway/.venv` yourself have to be installed again. If the Gateway does not start after the update, check the network and update once more as in the table.

If you added `voice-cpu` on Debian or Ubuntu with version 0.9.0 or earlier, run its install command under [Speech](#speech) once more and choose the same parts as before. It then also gets a small model (0.6 MB) that keeps noise from being taken for a word. Docker downloads it by itself.

## Meta Muse (beta)

Talk on your watch with the companion from your own Muse app. The Muse app manages its personality, memories and tools.

You need a Linux device with Bluetooth (such as a Raspberry Pi) and your own [SDK token](https://gadgets.muse.ai/settings/sdk-tokens). Copy `scripts/muse-pair-linux.sh` to that device and run `bash muse-pair-linux.sh` there to pair once, then import the `muse_pairing_bundle.json` it creates in the console.

> Do not use a device that already runs Muse Gadget. The script pairs it again, turns off its service and deletes its pairing data.

- Under Meta’s [terms](https://gadgets.muse.ai/sdk-terms), an SDK token is only for your own account and non-commercial use. Do not share the token or the pairing file.
- This is not an officially supported product, and it may change or stop working at any time. This project is not affiliated with or endorsed by Meta.
- After you clear the pairing in the console, also remove the device in the Muse app on your phone, under **Settings → Devices**.
