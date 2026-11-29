# Self-Hosted University Event Ticketing & Automated Bank Payment Verification

Production-ready Docker Compose stack for a single Ubuntu 24.04 Azure VM (`Standard_B2s`, 4 GB RAM). Combines **Pretix** (registration, QR ticket PDFs/emails, `pretixSCAN` gate check-in) with a custom **FastAPI + Gmail IMAP + Discord Bot Payment Matcher** tailored for Pakistani bank/Raast credit alerts.

Discord serves as the mobile admin interface for organizers; Pretix's built-in `/control/` panel handles desktop event configuration and reporting.

---

## Architecture & Security Isolation

```
Internet (HTTPS :443 / ACME :80)
   │
   ▼
┌────────────────────────────┐
│  caddy (80/443 host ports) │  Automatic Let's Encrypt TLS + Security Headers
└─────────────┬──────────────┘
              │ edge_net (proxies ONLY to pretix:80)
   ┌──────────┴───────────────────────────┐
   ▼                                      ▼
┌─────────────────────────┐    ┌───────────────────────────┐
│        pretix           │───▶│  matcher (non-root :8000) │
│   (standalone server)   │    │ FastAPI + IMAP + Discord  │
└──────────┬──────────────┘    └───────────────────────────┘
           │ pretix_internal (internal: true — NO internet/caddy/matcher access)
   ┌───────┴───────┐
   ▼               ▼
┌──────┐       ┌───────┐
│  db  │       │ redis │
│ PG16 │       │   7   │
└──────┘       └───────┘
```

### Key Hardening Controls
- **Minimal Host Surface:** Only `caddy` maps host ports (`80` and `443`). `db`, `redis`, `pretix`, and `matcher` publish no host ports.
- **Zero Public Exposure for Matcher:** `Caddyfile` proxies exclusively to `pretix:80`. The `matcher` FastAPI service is reachable only inside `edge_net`.
- **Network Segmentation:** `pretix_internal` is marked `internal: true` and connects only `pretix`, `db` (PostgreSQL 16), and `redis` (Redis 7).
- **Authenticated Internal Webhooks:** Pretix calls `http://matcher:8000/internal/webhook/pretix?secret=<PRETIX_WEBHOOK_SECRET>` (or passes `X-Webhook-Secret`), verified via constant-time `hmac.compare_digest`.
- **Atomic Concurrency Control:** SQLite (`WAL` mode + `foreign_keys=ON` + `busy_timeout=5000`) combined with `asyncio.Lock` and `BEGIN IMMEDIATE` prevents double-claims and duplicate button clicks.
- **Pretix-First Commit Rule:** An order is marked claimed/paid in SQLite **only after** `POST .../mark_paid/` succeeds on Pretix.
- **Discord RBAC:** Every slash command and persistent button verifies `DISCORD_ADMIN_ROLE_ID` or `DISCORD_ADMIN_USER_IDS` and replies ephemerally with `Unauthorized` otherwise.

---

## Repository Structure

```
.
├── docker-compose.yml            # Caddy, Pretix, Postgres 16, Redis 7, Matcher
├── Caddyfile                     # Automatic HTTPS + HSTS/security headers -> pretix:80
├── .env.example                  # Environment variable template
├── .gitignore                    # Excludes secrets, runtime data, SQLite DBs
├── etc/
│   └── pretix.cfg.example        # Hardened Pretix config template (PKR, Asia/Karachi, Argon2)
├── scripts/
│   └── setup-server.sh           # Idempotent Ubuntu 24.04 Docker + hardening + cron setup
└── matcher/
    ├── Dockerfile                # Python 3.12-slim running as non-root UID 10001
    ├── requirements.txt
    ├── app/
    │   ├── main.py               # FastAPI + lifespan (Gmail worker & Discord bot)
    │   ├── config.py             # Pydantic BaseSettings
    │   ├── database.py           # SQLite WAL persistence + BEGIN IMMEDIATE transactions
    │   ├── parsers.py            # Modular Pakistani bank email parser + fuzzy name match
    │   ├── gmail_worker.py       # Async Gmail IMAP polling loop (asyncio.to_thread)
    │   ├── pretix_client.py      # Async httpx Pretix REST API client
    │   ├── matching.py           # Bidirectional 2-pass matching engine
    │   └── discord_bot.py        # discord.py v2.3+ bot, slash commands, DynamicItem buttons
    └── tests/
        ├── conftest.py
        ├── test_parsers.py
        └── test_matching.py
```

---

## Deployment Checklist (Azure Ubuntu 24.04 VM)

### 1. DNS & Azure Firewall (NSG)
1. Create an **A record** pointing your domain (e.g. `tickets.example.edu.pk`) to your Azure VM's static public IP.
2. Configure the Azure **Network Security Group (NSG)** to allow inbound **TCP only** on:
   - `22` (SSH — restrict source IP to your admin IP if possible)
   - `80` (HTTP for Let's Encrypt ACME & HTTPS redirect)
   - `443` (HTTPS)
   Block all other inbound ports (do not open `5432`, `6379`, or `8000`).

### 2. Provision the Server
SSH into the Ubuntu 24.04 VM, clone this repository, and run the idempotent setup script:

```bash
chmod +x scripts/setup-server.sh
sudo bash scripts/setup-server.sh
```

This installs Docker Engine + Compose plugin, enables `fail2ban` and `unattended-upgrades`, creates `data/`, `etc/`, and `matcher_data/` with proper ownership (`15371:15371` for Pretix, `10001:10001` for Matcher), and configures `/etc/cron.d/pretix-cron` to run `docker exec pretix pretix cron` every 15 minutes.

### 3. Configure Secrets (`.env` and `etc/pretix.cfg`)

Generate strong secrets on the VM:
```bash
openssl rand -hex 32   # Use once for Pretix [django] secret
openssl rand -hex 32   # Use once for PRETIX_WEBHOOK_SECRET
openssl rand -hex 16   # Use for POSTGRES_PASSWORD and REDIS_PASSWORD
```

Create and secure `.env`:
```bash
cp .env.example .env
nano .env
chmod 0600 .env
```

Create and secure `etc/pretix.cfg`:
```bash
cp etc/pretix.cfg.example etc/pretix.cfg
nano etc/pretix.cfg
sudo chown 15371:15371 etc/pretix.cfg
sudo chmod 0700 etc/pretix.cfg
```

> **Important:** `POSTGRES_PASSWORD` and `REDIS_PASSWORD` in `.env` **must match** the passwords inside `etc/pretix.cfg` under `[database]`, `[redis]`, and `[celery]`.

### 4. Gmail App Password Setup
1. Use a dedicated Gmail account (e.g. `payments.society@gmail.com`) where bank credit alerts arrive (or auto-forward bank alerts into it).
2. Enable **2-Step Verification** on the Google Account.
3. Create a **16-character App Password** under Google Account Security -> App Passwords and place it in `GMAIL_APP_PASSWORD` (and in `etc/pretix.cfg` `[mail]` if Pretix also sends ticket emails via Gmail SMTP).
4. Set `ALLOWED_BANK_SENDERS` to the exact comma-separated `From` addresses of your banks (e.g. `alerts@meezanbank.com,noreply@bankalfalah.com,alerts@hbl.com,no-reply@sadapay.pk`).

### 5. Discord Bot Setup
1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and create a New Application -> **Bot**.
2. Copy the Bot Token into `DISCORD_BOT_TOKEN` (default intents only; no privileged intents are needed).
3. Under **OAuth2 -> URL Generator**:
   - Scopes: `bot`, `applications.commands`
   - Bot Permissions: `View Channels`, `Send Messages`, `Embed Links`, `Read Message History`
4. Invite the bot to your Discord server.
5. Enable **Developer Mode** in Discord User Settings -> Advanced, then right-click & copy IDs for:
   - `DISCORD_GUILD_ID`
   - `DISCORD_PENDING_CHANNEL_ID` (e.g. `#pending-orders`)
   - `DISCORD_VERIFIED_CHANNEL_ID` (e.g. `#auto-verified`)
   - `DISCORD_BANK_EMAILS_CHANNEL_ID` (e.g. `#bank-emails`)
   - `DISCORD_ADMIN_ROLE_ID` and/or `DISCORD_ADMIN_USER_IDS`

### 6. Start the Stack
```bash
docker compose up -d --build
docker compose ps
docker compose logs -f caddy pretix matcher
```

### 7. Configure Pretix (`/control/`)
1. Visit `https://<YOUR_DOMAIN>/control/` and log in with Pretix's initial credentials (`admin@localhost` / `admin`), then **immediately change the password** (or create a personal superuser and delete the default).
2. Create your **Organizer** (`PRETIX_ORGANIZER_SLUG`) and **Event** (`PRETIX_EVENT_SLUG`), setting Currency to `PKR` and Timezone to `Asia/Karachi`.
3. Under **Organizer -> Team -> API Tokens** (or User/Team token with order read & mark_paid/cancel permissions), generate an API token and set `PRETIX_API_TOKEN` in `.env`.
4. Under **Event -> Products -> Questions**, create two required text questions (set under **Advanced -> Internal identifier**, and configure to ask once / on the first item so multi-ticket buyers aren't prompted repeatedly):
   - Identifier: `PAYMENT_TID` (e.g. "Bank Transaction / Reference ID (TID / RRN)")
   - Identifier: `SENDER_NAME` (e.g. "Account Holder / Sender Name on Bank Transfer")
5. Enable **Bank Transfer** (manual payment) plugin in Pretix so orders start in pending (`n`) state with your bank/Raast account instructions displayed to students, and disable automatic unpaid order expiry (or set a long payment deadline) so late transfers aren't auto-expired.
6. Under **Organizer -> Webhooks** (or Event Webhooks), create a webhook:
   - Target URL: `http://matcher:8000/internal/webhook/pretix?secret=<PRETIX_WEBHOOK_SECRET>`
   - Events: `pretix.event.order.placed`, `pretix.event.order.paid`, `pretix.event.order.canceled`
7. Restart `matcher` so it picks up the final Pretix token:
   ```bash
   docker compose restart matcher
   ```
8. For gate check-in, install **pretixSCAN** on gate staff phones and link them via Event -> Check-in Devices.

---

## How the 2-Pass Auto-Matching Engine Works

Matching runs bidirectionally whenever a new Pretix order webhook arrives OR a new bank credit email is parsed from Gmail IMAP:

1. **Pass 1 (Exact Reference ID):**
   Matches an unclaimed bank email whose `ref_id` equals the student's `submitted_ref_id` (non-empty, case-insensitive) and `amount >= expected_amount`.
2. **Pass 2 (Cross-Bank Raast/IBFT Fuzzy Fallback):**
   If Pass 1 finds no match, searches unclaimed emails within `±30 minutes` (`MATCH_TIME_WINDOW_MINUTES`) where `amount >= expected_amount` and `names_are_similar(email.sender_name, order.submitted_sender_name)` (cleaned uppercase substring or `SequenceMatcher >= 0.80`).
3. **Ambiguity Guard:**
   Auto-approval triggers **only** when **exactly 1** email and **exactly 1** pending order match. Any `0` or `2+` ambiguity stays `PENDING` for manual review in `#pending-orders`.

### Discord Admin Controls
- **Pending Card Buttons:**
  - `✅ Approve & Send QR` — Marks order paid in Pretix (`send_mail: true`), sets `MANUAL_PAID`, turns card green.
  - `❌ Cancel Order` — Opens an ephemeral `Confirm Cancel` prompt (`order:confirm_cancel:<order_code>`) to prevent accidental taps before canceling in Pretix.
- **Slash Commands:**
  - `/stats` — Counts of Auto-Paid, Manual-Paid, Pending, Canceled, Unclaimed Emails, and Total PKR collected.
  - `/pending` — Lists up to 10 pending orders.
  - `/unclaimed` — Lists up to 10 unclaimed bank emails with `#id`.
  - `/lookup <query>` — Searches orders by code, email, name, or TID.
  - `/approve <order_code> [email_id]` — Approves an order and optionally links & claims an unclaimed bank email `#id`.

---

## Running Unit Tests

Run locally (with dependencies installed):
```bash
cd matcher
pytest -v
```

Or run inside the built Docker image without installing Python packages on the host:
```bash
docker compose build matcher
docker compose run --rm --no-deps -v "$(pwd)/matcher/tests:/app/tests:ro" matcher pytest -v /app/tests
```
