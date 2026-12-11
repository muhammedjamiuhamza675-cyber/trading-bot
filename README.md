# HAMZZYFX Telegram Trading Bot

HAMZZYFX runs entirely in Telegram. It uses Telegram commands and short, guided conversations; there is no web server or Mini App. Market data and trading execution use MetaApi Cloud for each user's own MT5 account.

## Setup

1. Create a Telegram bot with BotFather and set `TELEGRAM_BOT_TOKEN`.
2. Set `ADMIN_ID` to the Main Admin's numeric Telegram user ID.
3. Set `METAAPI_TOKEN` to the MetaApi Cloud token. The bot can provision a MetaApi account when a user chooses `create` during `/addaccount`.
4. Install dependencies with `python -m pip install -r requirements.txt` and start with `python main.py`.
5. On Railway, deploy the Dockerfile as a worker process and attach a persistent volume at `/data`. The bot uses long polling; it does not need a public domain, `WEBAPP_URL`, or a health-check route. Run one replica to avoid two bots polling the same token.

Copy `.env.example` to `.env` for local use. Never commit `.env`, tokens, broker passwords, or the SQLite database. Keep `DATA_DIR` persistent: it contains both the database and the encryption key needed to decrypt saved MT5 passwords.

## Telegram commands

- `/start`, `/help`
- `/addaccount DEMO|PROP|REAL` — guided, type-checked MT5 connection in a private chat
- `/account [DEMO|PROP|REAL]` — check a specific login; `/account remove [MODE]` removes it after managed positions are closed
- `/status`, `/signal`, `/signals`, `/bestpair`, `/positions`, `/execute`, `/trading`, `/demo`, `/risk SYMBOL RISK% STOP_POINTS`, `/news`
- `/pair`, `/timeframe`, `/strategy` — configure personal analysis; scalping uses M5, intraday M15, swing H4
- `/backtest [PAIR] [TIMEFRAME] [BARS]` — historical replay using your selected strategies and estimated execution costs; no orders are placed
- `/copytrade BUY XAUUSD 2650 SL 2640 TP 2670` — review and confirm a submitted signal; this does not mirror another account
- `/setprop`, `/propstatus`, `/propfirms`, `/checkfirm` — Prop account rules and configured firm notes
- `/close ID`, `/halfclose ID`, `/breakeven ID` — manage one position listed by `/positions`
- `/journal [weekly]`, `/weeklyreport`, `/streak`, `/payout`, `/newsfilter`, `/learn`, `/quiz`
- `/teacher`, `/exit`, `/voice on`, `/voice off`, `/voice sample`
- `/autotrade on` or `/autotrade off` — user opt-in after Admin enables Auto Mode; `/autorisk` shows your per-trade auto risk and `/autorisk 0.5` sets it to 0.5% (bounded by the Admin's `max_user_risk_pct`)
- `/premium`, `/support`
- Main Admin: `/admin`, `/grant`, `/enabletrading`, `/autotrade enable DEMO` (or `DEMO REAL`), `/autotrade disable`, `/execution auto|signal`, `/proprule list|set|json`, `/newsfilter on|off`, `/disabletrading`, `/pause`, `/resume`

The bot only publishes the compact command list in Telegram. Inline buttons remain inside specific workflows where they prevent mistakes, such as the explicit final confirmation before placing a trade.

## Connecting MT5

Run `/addaccount DEMO`, `/addaccount PROP`, or `/addaccount REAL` in a private chat. Send your numeric MT5 login, password, exact broker server name, then either your existing MetaApi account ID or `create` to have MetaApi provision and deploy one. The bot synchronizes with MetaApi, verifies the login type and reads account information before saving the encrypted password in that mode's slot. If verification fails, it does not save the account. The same login cannot be assigned to multiple slots or users.

Telegram messages are sent through Telegram's service. The bot attempts to delete the password message after receiving it, but Telegram may not allow deletion in every circumstance. Start setup only in a private chat. If possible, use a dedicated trading account and rotate its password if you later suspect it was exposed. The connection still depends on a valid broker login, exact server, MetaApi token, MetaApi service availability, and account permissions.

The bot supports distinct MT5 Demo, Prop, and Real logins for each Telegram user. Existing single-account records must be reconnected with `/addaccount MODE` because the old database did not record account type. Premium access or Admin authorization is required. Real/Prop execution remains disabled until the Main Admin enables it. Auto Mode also starts OFF; the Main Admin must enable the desired mode, and each eligible user must opt in with `/autotrade on`. A connected account is not permission to trade automatically. Demo means a real broker Demo login and sends orders to that account; it is no longer the internal balance simulator.

## AI analyzer

Core signal analysis works without an AI API key. AI is an optional confirmer that can add up to 20 score points; with no key or an unavailable provider, the core signal engine continues on its own. Configure an OpenAI-compatible chat-completions provider using `AI_API_KEY`, `AI_BASE_URL` (for example `https://api.openai.com/v1`), and `AI_MODEL_ID` (a model enabled for your provider account). The application reads these from environment variables; set them in Railway Variables or local `.env`. `AI_API_KEY` is the variable name; it can hold an OpenAI key or a compatible provider's key.

## Voice and AI Teacher

Voice alerts use Telegram voice notes and are off by default. Use `/voice on` or `/voice off`. Edge TTS and ffmpeg are required to generate voice notes; text notifications continue if voice synthesis is unavailable. The AI Teacher is available through `/teacher [question]`; send follow-up questions while it is active and use `/exit` to stop it. It requires a configured AI provider and any applicable access grant.

## Safety

- Live and automatic orders are disabled by default and remain subject to signal review, risk checks, and broker availability.
- Every live order must have a stop loss and take profit.
- A signal button opens a review. The user chooses one mode, checks the quote and risk, then gives a separate final confirmation. A repeated submit for the same saved signal/mode is blocked to reduce duplicate orders.
- Automatic orders stop if a required calendar is stale/unavailable. Manual review displays the warning; Prop firm news restrictions cannot be overridden.
- Existing Prop account profiles read the current Admin template. Unverified templates block new Prop trades; use `/proprule json` to maintain complete rules and verify a current HTTPS source.
- `/disabletrading` is the emergency stop for new live orders. Verify actual positions in MT5 after any interruption.
- Signals, AI scores, and backtests are estimates, not guarantees. Trading can lose money.

## Local checks

```powershell
python -m venv .venv
. .venv/Scripts/Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pytest
python -m compileall -q .
```
