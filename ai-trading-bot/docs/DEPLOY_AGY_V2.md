# Deploying AI Trading Bot v2 (Antigravity CLI + Gemini 4 Neon) on Ubuntu EC2

## 1. Install & Authenticate Antigravity CLI (`agy`) Over SSH

1. SSH into your Ubuntu EC2 instance and install `agy` following the official CLI quickstart (`https://antigravity.google/docs/getting-started`). Verify it is on `PATH`:
   ```bash
   agy --version
   ```
2. Run `agy` interactively once over SSH. Because there is no local browser on EC2, `agy` automatically enters its **Remote SSH OAuth flow**:
   - Copy the printed authorization URL into your local browser.
   - Sign in with your **paid Google AI Pro** (or Ultra) Google Account.
   - Paste the authorization code back into the EC2 terminal.
3. Verify Gemini 4 Neon availability and quota visibility:
   ```bash
   agy models | grep gemini-4-neon
   agy usage --json
   ```

## 2. Pull Branch & Update Python Environment

```bash
cd ~/ai-trading-bot
git fetch origin
git checkout feat/agentic-agy-v2

conda activate trading-bot
pip install -r ai-trading-bot/requirements.txt
```

## 3. Configure Environment (`ai-trading-bot/config/.env`)

Ensure your `.env` includes Dhan TOTP credentials, Telegram credentials, and SMTP credentials for quota alerts (<25% warning / <10% critical / auth errors):

```env
DHAN_CLIENT_ID=...
DHAN_PIN=...
DHAN_TOTP_SECRET=...

TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...

# Example: Gmail SMTP with an App Password
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=your_email@gmail.com
SMTP_PASSWORD=your_16_char_app_password
ALERT_EMAIL_FROM=your_email@gmail.com
ALERT_EMAIL_TO=your_email@gmail.com
```

## 4. Clean Slate for Experiment 2

Archive any Experiment 1 DB if present, update `experiment.start_date` in `ai-trading-bot/config/config.yaml` to your launch date, and initialize a fresh SQLite DB:

```bash
cd ~/ai-trading-bot/ai-trading-bot
mv data/trading_bot.db data/trading_bot_exp1_archive.db 2>/dev/null || true
python scripts/setup_db.py
```

Run a single manual dry-run cycle to confirm Dhan + `trading-mcp` + `agy` + Gemini 4 Neon end-to-end:

```bash
python main.py --premarket
python main.py --once
```

## 5. Rebuild & Restart Services

```bash
# Rebuild Next.js dashboard (trajectories, theses, quota, playbook)
cd ~/ai-trading-bot/dashboard
npm ci
npm run build

# Ensure trading-bot.service PATH includes `agy` (e.g., ~/.local/bin or /usr/local/bin)
sudo systemctl restart trading-bot.service
sudo systemctl restart trading-dashboard.service
sudo journalctl -u trading-bot.service -f
```

## 6. Switching Antigravity Accounts After Market Close (If Quota Alert Fires)

When `QuotaGuard` emails/Telegraphs you at `<25%` remaining, wait until after 16:10 IST (post EOD strategy review), then:

```bash
sudo systemctl stop trading-bot.service
agy   # run /logout inside TUI, exit, then run `agy` again to sign into the other account
agy usage --json
sudo systemctl start trading-bot.service
```
