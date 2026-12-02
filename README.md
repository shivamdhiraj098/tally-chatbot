# Multi-Company TallyPrime AI Telegram Chatbot

Access all your company's TallyPrime data (Balance Sheets, Profit & Loss, Cash & Bank Books, Party Ledgers, Receivables/Payables Ageing, Daybook, GST, Stock Summary) in **plain English on Telegram from any mobile anywhere in India — 24/7, even when your office PCs and TallyPrime are turned off.**

---

## How the Architecture Works

```
┌──────────────────────────────────────────────┐
│  OFFICE LAN (Ethernet / "White Wires")       │
│  Employee PCs running TallyPrime (Multi-User)│
│  [PC-1 :9000]  [PC-2 :9000]  [Main PC :9000] │
│                      │                       │
│         Read-Only XML over LAN (5ms ping)    │
│                      ▼                       │
│      Lightweight Windows Sync Agent          │
│   • Zero load when Tally is OFF              │
│   • Incremental ALTERID delta sync (60s)     │
│   • Outbound HTTPS + Gzip (no open ports!)   │
└──────────────────────┬───────────────────────┘
                       │ HTTPS (X-API-Key)
                       ▼
┌──────────────────────────────────────────────┐
│  CLOUD BACKEND (Railway / Render / VPS)      │
│  • FastAPI Sync Ingestion API                │
│  • Normalized Multi-Company PostgreSQL DB    │
│  • Audit-Grade Tally Accounting Engine       │
│  • Google Gemini AI Analyst (Free Tier)      │
│  • Whitelisted Owners-Only Telegram Bot      │
└──────────────────────┬───────────────────────┘
                       │ Telegram (24/7)
                       ▼
           Owners' Mobile Phones (Anywhere in India)
```

### Why the Database Handles Enormous Multi-Company Data Accurately
- **Normalized Relational Accounting Schema:** Every company is isolated by `company_id` (unique Tally `GUID`) across `account_groups`, `ledgers`, `vouchers`, `voucher_ledger_entries`, `bill_allocations`, `stock_items`, `stock_snapshots`, and `voucher_inventory_entries`.
- **Automatic Tally Group Hierarchy Resolution:** Even deeply nested custom groups (e.g., `Current Assets > Sundry Debtors > West Zone Debtors`) are automatically mapped to Tally's 28 canonical groups and denormalized onto indexed columns for sub-15ms reporting.
- **Exact Double-Entry Math:** Preserves Tally's native sign convention (`amount < 0 = Dr`, `amount > 0 = Cr`) alongside explicit `debit_amount` / `credit_amount` columns, excludes cancelled/optional/deleted vouchers, and verifies `Assets == Liabilities + Net Profit` on every Balance Sheet.
- **Zero-Hallucination AI:** Google Gemini calls 12 deterministic, audited financial tools (with a strictly read-only SQL fallback for custom cross-company questions) and translates exact numbers into plain English with Indian `₹` Lakhs/Crores formatting and a **"Data synced as of"** timestamp.

---

## Step 1: Test Everything Right Now (No Tally Installed Needed!)

Because you don't have Tally installed on your laptop yet, this project includes a **realistic 3-company TallyPrime XML Simulator** (`Bharat Steel & Hardware Traders Pvt. Ltd.`, `Shree Ganesh Agro Manufacturing LLP`, and `Apex Logistics & Warehousing Services`) that speaks the exact real TallyPrime XML protocol on port `9000`.

### Option A — Instant Automated End-to-End Demo (30 seconds)
```powershell
.\.venv\Scripts\python.exe -m scripts.demo_e2e
```
This automatically starts the TallyPrime Simulator + Cloud API, syncs all 3 companies, verifies every Balance Sheet tallies to ₹0.00, simulates an employee entering evening vouchers, proves only the 2 new vouchers sync via `ALTERID`, shuts off Tally, and proves offline queries still work!

### Option B — Full Live Local Stack + Your Real Telegram Bot!
1. Copy `.env.example` to `.env` and fill in:
   - `GEMINI_API_KEY` — free key from [Google AI Studio](https://aistudio.google.com/apikey)
   - `TELEGRAM_BOT_TOKEN` — create a bot via `@BotFather` on Telegram
   - `ALLOWED_TELEGRAM_IDS` — your numeric Telegram User ID (message `@userinfobot` on Telegram or send `/myid` to your bot)
2. Open **4 PowerShell terminals** (or run with `docker compose up` for Postgres + API + Bot):
   ```powershell
   # Terminal 1: Start Simulated TallyPrime on port 9000
   .\.venv\Scripts\python.exe -m tally_simulator.server

   # Terminal 2: Start Cloud FastAPI Server on port 8000
   .\.venv\Scripts\uvicorn.exe backend.main:app --host 0.0.0.0 --port 8000

   # Terminal 3: Start Office Sync Agent (syncs every 60s)
   .\.venv\Scripts\python.exe -m sync_agent.agent

   # Terminal 4: Start Telegram Bot (message it from your phone!)
   .\.venv\Scripts\python.exe -m backend.run_bot
   ```
3. **Simulate evening updates & shutting Tally off live!**
   ```powershell
   # Simulate an employee entering 2 new evening vouchers in Tally:
   Invoke-RestMethod -Method Post http://127.0.0.1:9000/sim/add-evening-vouchers

   # Simulate shutting down TallyPrime at night:
   Invoke-RestMethod -Method Post http://127.0.0.1:9000/sim/toggle-online
   ```
4. Or chat directly in your terminal without Telegram:
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.cli_chat
   ```

---

## Step 2: Deploy Cloud Backend for \$0/Month Forever (No Credit Card Needed!)

The easiest **100% free forever** cloud stack (zero server management, zero credit card, automatic HTTPS + automatic Telegram Webhook registration):

1. **Create Free PostgreSQL Database on [Neon](https://neon.tech) (\$0 forever, 512 MB, never expires):**
   - Sign in → Create Project → copy your **Connection String** (`postgresql://...`).
2. **Push this repository to a Private GitHub Repo.**
3. **Deploy on [Render](https://render.com) (\$0 forever, no credit card):**
   - Click **New + → Blueprint** → connect your private GitHub repo (Render automatically reads `render.yaml` on `plan: free`, Singapore region).
   - Paste these 4 environment variables when prompted:
     - `DATABASE_URL` = your Neon connection string
     - `GEMINI_API_KEY` = your free key from [Google AI Studio](https://aistudio.google.com/apikey)
     - `TELEGRAM_BOT_TOKEN` = your token from `@BotFather`
     - `ALLOWED_TELEGRAM_IDS` = your numeric Telegram ID from `@userinfobot`
   - Click **Apply**. Render auto-generates `SYNC_API_KEY`, builds the container, and **automatically registers your Telegram Webhook**!
   - Copy your live URL (`https://tally-ai-cloud.onrender.com`) and the generated `SYNC_API_KEY` from Render's Environment tab.

### Alternative: Docker Compose (VPS / AWS Mumbai / Local PostgreSQL)
```bash
cp .env.example .env
# Edit .env with strong SYNC_API_KEY, GEMINI_API_KEY, TELEGRAM_BOT_TOKEN, ALLOWED_TELEGRAM_IDS
docker compose up -d --build
```

---

## Step 3: Connect to Your Real Office TallyPrime LAN Setup

Your office runs multi-user **TallyPrime over LAN (Ethernet cables)** — meaning Tally works internally without internet. To sync safely to your cloud database:

1. **Pick ONE PC on the office LAN that has internet access** (ideally the Main Tally Server PC, or any office PC connected to both the office LAN switch and office broadband/Wi-Fi).
2. **Enable TallyPrime's built-in read-only XML Server (Port 9000)** on the Main PC (and optionally on employee PCs if different people open different companies):
   - In TallyPrime: Press **F1 (Help) → Settings → Connectivity → Client/Server Configuration**
   - Set **TallyPrime acts as:** `Both` (or `Server`)
   - Set **Enable ODBC:** `Yes`
   - **Port:** `9000` (default)
   - Restart TallyPrime. (100% safe — does not affect multi-user LAN working!)
   - *(Tip for the Main Server PC)*: In `tally.ini`, you can set `Default Companies = Yes` and `Load = <company_numbers>` so all companies are always loaded on the Main PC for automatic syncing.
3. **Install the lightweight Sync Agent on that ONE office PC:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements-agent.txt
   copy sync_agent\agent_config.example.yaml sync_agent\agent_config.yaml
   ```
   Edit `sync_agent\agent_config.yaml`:
   - Set `cloud_api_url` to your deployed Cloud API HTTPS URL
   - Set `sync_api_key` to match your Cloud Backend `.env`
   - Set `tally_endpoints` to `["http://localhost:9000"]` — OR list multiple LAN PC IPs (e.g., `["http://192.168.1.10:9000", "http://192.168.1.11:9000"]`) so whichever employee opens a company gets synced automatically!
4. **Install as a silent auto-start Windows background task:**
   ```powershell
   .\sync_agent\install_windows_service.ps1
   ```
   - Runs invisibly whenever Windows starts.
   - **Zero load when Tally is closed** — sleeps quietly until Tally starts again.
   - **Never writes to Tally** — strictly read-only XML exports.
   - **Zero firewall/router port forwarding needed** — outbound HTTPS only.

---

## Telegram Commands & Example Questions

**Instant Commands (zero AI wait / works even without Gemini quota):**
- `/overview` — Consolidated CEO snapshot across all companies
- `/companies` — All synced companies, voucher counts & sync timestamps
- `/status` — Office Tally online/offline status
- `/cash [company]` — Cash & Bank balances (all companies or specific one)
- `/pnl <company>` — Profit & Loss statement
- `/bs <company>` — Balance Sheet with double-entry check
- `/adduser <telegram_id> [name]` — Whitelist another owner/admin
- `/myid` — Show your Telegram User ID
- `/clear` — Reset conversation memory

**Natural Language Questions (powered by Google Gemini):**
- *"How much total cash and bank balance do we have across all companies today?"*
- *"What is Bharat Steel's net profit this financial year?"*
- *"Who owes Bharat Steel money overdue by more than 30 days?"*
- *"Show me Sharma Infrastructure's complete ledger statement"*
- *"Compare Bharat Steel's monthly sales from April to November"*
- *"What is our closing stock valuation across all items?"*
- *"How much net GST is payable for Bharat Steel this FY?"*

---

## Running Tests
```powershell
.\.venv\Scripts\pytest.exe -v
```
