# Security

*[中文在下方](#安全性)*

## Reporting a vulnerability

Please open the **Security** tab of this repository and choose **Report a vulnerability**. Do not open a public issue. Include the version (release or commit), the steps to reproduce it and what could happen, and remove keys and personal data.

XingYu is maintained by one person. Only the latest version receives fixes, and there is no guaranteed response time.

## Before you use it

- The Gateway is made for one person or one household to host for themselves. It has no separate users: whoever can sign in sees every conversation, memory and setting.
- Until an access key is set, it only accepts connections from the same machine.
- To connect from outside, use a reverse proxy with HTTPS or a VPN. Do not expose the port to the internet.
- Connections inside your network over `http://` and `ws://` are **not encrypted**: others on the same network may be able to read conversations and the access key.
- `gateway/data/` and `.env` (in the main folder for Docker, otherwise in `gateway/`) hold conversations, memories and the API keys of your services, and they are **not encrypted**. Keep that in mind when you make backups or share files.
- Local MCP servers (`stdio`) run commands on the host. By default they cannot be added or changed from the web console.

---

# 安全性

## 回報漏洞

請到這個 repo 的 **Security** 分頁按 **Report a vulnerability** 私下回報，不要開公開的 issue。請寫明版本（Release 或 commit）、重現步驟和可能的影響，並移除金鑰和個人資料。

星語由一個人維護，只修正最新的版本，無法保證回覆的時間。

## 使用前請先了解

- Gateway 是給一個人或一個家庭自己架設的，沒有分使用者。能登入的人就看得到全部的對話、記憶和設定。
- 尚未設定存取金鑰時，只接受同一台主機的連線。
- 要從外面連線時，請使用 HTTPS 的反向代理或 VPN，不要直接把埠號開放到網際網路。
- 在區域網路內用 `http://`、`ws://` 連線時**沒有加密**，同一個網路的人可能看得到對話和存取金鑰。
- `gateway/data/` 和 `.env`（Docker 在根目錄，其他方式在 `gateway/`）裡有對話紀錄、記憶和各家服務的 API Key，**沒有加密**。備份和分享時請留意。
- 本機的 MCP 伺服器（`stdio`）會在主機上執行指令，預設不能從網頁新增或修改。
