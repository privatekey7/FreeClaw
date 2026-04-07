[🇷🇺 Русский](README.md) | [🇬🇧 English](README_EN.md)

# FreeClaw

> Fill in the config — get a free OpenClaw agent in Telegram in a couple of minutes. No rate-limit errors.

```
python freeclaw.py
```

One command and OpenClaw with Qwen 3.6 is running on your server. The bot replies in Telegram, the server runs itself.

---

## What you need

| What                 | Where to get it                                                                  |
| -------------------- | -------------------------------------------------------------------------------- |
| **Linux VPS**        | [Immers Cloud](https://immers.cloud/signup/r/20200424-7724799-680/) (+20% bonus on first deposit via ref. link), Hetzner, DigitalOcean, Timeweb... Ubuntu 20/22/24 |
| **Telegram bot**     | [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token               |
| **Your Telegram ID** | Message [@userinfobot](https://t.me/userinfobot) — it will reply with your ID   |
| **OpenRouter keys**  | [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys) → Create Key |
| **Proxies**          | One per key — [Travchis Proxies](https://dashboard.travchisproxies.com/billing/aff.php?aff=1488) |

> **Why a proxy per key?** OpenRouter sees your IP address. If all keys come from the same IP — the shared limit runs out fast. With different proxies each key gets an independent limit. 1 key = 50 req/day.

---

## Setup

### 1 — Clone and install dependencies

```bash
git clone https://github.com/your-repo/FreeClaw
cd FreeClaw
pip install -r requirements.txt
```

### 2 — Fill in `config.yaml`

```yaml
# Bot token from @BotFather
bot_token: "1234567890:AABBCCddEEFFggHHiiJJkkLL..."

# Your Telegram ID (get it from @userinfobot)
telegram_user_id: 123456789

# SSH connection to your server
server:
  host: "1.2.3.4"
  user: "ubuntu"
  key_path: "my-server-key.pem"   # or: password: "yourpassword"

# OpenRouter keys — each with its own proxy
keys:
  - api_key: "sk-or-v1-FIRST_KEY"
    proxy: "http://user:pass@1.2.3.4:3128"

  - api_key: "sk-or-v1-SECOND_KEY"
    proxy: "http://user:pass@5.6.7.8:3128"

  # Add as many as you like:
  # - api_key: "sk-or-v1-THIRD_KEY"
  #   proxy: "http://user:pass@9.10.11.12:3128"
```

### 3 — Run

```bash
python freeclaw.py
```

The script will install Node.js, OpenClaw, deploy the proxy and start the bot. Takes **2–3 minutes**.

After deployment, the real remaining quota for each key is shown:

```
  Key limits remaining:
    ...940ac6bc  ██████████  49/50 req/day  ✓ active
    ...f19a6123  █████████░  47/50 req/day  ✓ active
    ...cfcc4c1d  ░░░░░░░░░░   0/50 req/day  ✗ daily limit

  Total:  96/150 req/day available  (64%)
  ⚠ Keys at daily limit will reset at 00:00 UTC
```

### 4 — Message your bot

Open Telegram, find your bot and start chatting 🎉

---

## How it works

```
Telegram  →  OpenClaw  →  Proxy (localhost)  →  OpenRouter  →  AI
```

**Automatic model selection** — FreeClaw always tries Qwen 3.6 (1M context) first. If the model is overloaded or all keys hit 429 on it, the proxy transparently switches to the next one — you never see an error:

| Priority | Model                | Context           |
| -------- | -------------------- | ----------------- |
| 1        | Qwen 3.6 Plus        | 1 000 000 tokens  |
| 2        | GPT-OSS 120B         | 131 072 tokens    |
| 3        | MiniMax M2.5         | 196 608 tokens    |
| 4        | NVIDIA Nemotron 120B | 262 144 tokens    |
| ...      | 6 more fallbacks     | —                 |

**Key rotation** — requests are distributed evenly across all keys via different IPs. Counters are synced from real OpenRouter response headers (`x-ratelimit-remaining-requests`).

**Smart 429 handling:**
- *Per-minute 429* — key enters a 65-second cooldown, the next request is routed through a different key
- *Daily 429* — key is disabled until 00:00 UTC, no retries wasted
- *All keys 429 on one model* — model is marked overloaded for 5 minutes, proxy moves to the next in the chain

---

## Adding more keys

Just add new entries to `config.yaml` → `keys` section and run the script again:

```bash
python freeclaw.py
```

Everything updates automatically — no manual bot restart needed.

---

## Project structure

```
FreeClaw/
├── freeclaw.py          ← Run this: deploys everything to the server
├── openrouter_proxy.py  ← Deployed to the server automatically
├── config.yaml          ← Your config
└── requirements.txt
```

---

## FAQ

**Bot not responding after install?**
Wait 30–60 seconds after the first run — OpenClaw is starting up. Then message your bot.

**Do I need to change the proxy after installation?**
No. Proxies are stored on the server and work permanently.

**Can I run without proxies?**
Yes, but then all keys share the same IP and the total daily limit will be the same as a single key.

**Connection error when running the script?**
The script automatically retries 3 times. If all three fail — check the IP in `config.yaml`, the permissions on your `.pem` file (`chmod 600 key.pem`), and that port 22 is open.

**Which VPS provider should I use?**
Any provider with Ubuntu 20/22/24. From $4/month. We recommend [Immers Cloud](https://immers.cloud/signup/r/20200424-7724799-680/) — sign up via the ref. link and get **+20% bonus on your first deposit**. Also works great with: Hetzner CX22, DigitalOcean Droplet, Timeweb Cloud.
