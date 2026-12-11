# 🛃 AI Assistant for Customs Brokers (Telegram bot)

**English** · [Русский](README.ru.md)

[![CI](https://github.com/ytetemir-stack/customs-declarant-bot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ytetemir-stack/customs-declarant-bot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ytetemir-stack/customs-declarant-bot)](https://github.com/ytetemir-stack/customs-declarant-bot/releases)
[![Telegram](https://img.shields.io/badge/Telegram-@declarantkz__bot-26A5E4?logo=telegram&logoColor=white)](https://t.me/declarantkz_bot)

**Try it:** [@declarantkz_bot](https://t.me/declarantkz_bot)

A Telegram bot that takes the routine out of a customs broker's day in Kazakhstan (Eurasian Economic Union): it translates Chinese shipping documents into Russian PDFs, suggests and verifies HS codes (TN VED EAEU), drafts box 31 of the customs declaration, cross-checks document packages and declaration drafts, and calculates duties in tenge at the National Bank of Kazakhstan rate. It runs in production on a VPS in Docker, with prepaid per-user billing in KZT.

## Features

| Feature | What it does | Output |
|---|---|---|
| 📄 Translate to PDF | Photos, scans, PDF, Excel, Word in Chinese → translation that keeps the layout: letterhead, headings, tables, one document per page | PDF |
| 🔍 Translate + analyze | Same, plus a summary (shipper, consignee, goods, weight, value) and a check for inconsistencies | Message + PDF |
| 🔎 HS code | Picks and verifies the 10-digit EAEU code with reasoning under the General Rules of Interpretation, alternatives, duty rate, VAT, certification requirements and risks. Codes are verified by searching official reference sources | Excel / PDF |
| 📝 Box 31 | Ready-to-paste goods description for box 31 following the official filling rules (EEC Decision No. 257). Missing data is flagged as `[УТОЧНИТЬ]` (to be clarified) | Text + Excel / PDF |
| 🗂 Split a package | One large PDF / ZIP / photos → each document as a separate file, an inventory with box 44 document codes, and a cross-check between documents | PDFs + Excel |
| ✅ Declaration check | Compares a declaration draft against the invoice, packing list, CMR and contract box by box: ❌ / ⚠️ / ✅ with an explanation | Report |
| 📋 Declaration data | Values for declaration boxes extracted from documents, each with its source, ready to enter into the filing software (Sector+) | Excel |
| 🧮 Duty calculator | Import duty (including compound rates), excise, VAT and customs fee in KZT | Calculation |
| 💱 NBK rates | Official National Bank of Kazakhstan rates for any date, currency conversion | Message |
| 👤 Account | Balance in KZT, charge history, how to top up | Message |

The full user guide and server setup (in Russian): [docs/USER_GUIDE.md](docs/USER_GUIDE.md).

## Tech stack

- **Python 3.12**, async **python-telegram-bot 22**
- **Claude API** (Anthropic SDK): Haiku for plain translation, Sonnet for translation with analysis, Opus for HS classification, box 31 and declaration checks
- **Tool use**: the built-in `web_search` tool to verify codes and rates against reference sources (alta.ru, tks.ru, EEC, Kazakhstan State Revenue Committee, adilet), plus a custom "submit" tool with a strict JSON schema for structured output
- **WeasyPrint** (HTML → translation PDF), **fpdf2**, **openpyxl**, **python-docx**, **pypdf**, **Pillow**
- **SQLite**: balances, transactions, API cost tracking
- **httpx**: exchange rates straight from nationalbank.kz
- **Docker** for VPS deployment

## Architecture

```
Telegram ──► bot.py ──────────────┬──► files_in.py      photo/PDF/Excel/Word/ZIP intake → Claude content blocks
             (menu, flows,        ├──► package.py       document packages: unpacking, size limits, PDF splitting
              queues, account)    ├──► claude_calls.py  Claude requests: translation, HS codes, box 31, declarations
                                  │                      (web_search + strict response schema)
                                  ├──► calc.py          duty arithmetic (no LLM involved)
                                  ├──► nbk_rates.py     National Bank rates via the nbrk package (PyPI)
                                  ├──► translation_pdf.py  HTML sanitizing and translation PDF layout
                                  ├──► reports.py       Excel/PDF/Word reports
                                  └──► billing.py       SQLite: balances, charges, /stats, daily report
```

Design decisions worth noting:

- **The LLM finds, the code calculates.** Claude finds and confirms rates and parameters through search, while `calc.py` does the KZT arithmetic, so the totals have no math errors.
- **Structured output through tool use.** The model returns its result by calling a tool with a strict JSON schema, which is then rendered into Excel and PDF. Rates that could not be confirmed are flagged explicitly.
- **Model routing.** A cheap model handles plain translation and a strong one handles classification, so a translation costs a few cents.
- **Usage-based billing.** Actual token and search usage from each API response is converted to KZT at the NBK dollar rate, multiplied by a markup and charged to the user's balance. Failed requests are not charged.
- **Safe rendering.** Model-generated HTML goes through a tag and attribute allowlist before it is rendered to PDF.
- **Size limits.** Photos are downscaled to 1600 px and document packages are split to fit the API request limit.
- **Abuse protection** (`security.py`): rate limiting with auto-block and an owner alert, a persistent block list, one Claude job per user plus a global cap on parallel requests, ZIP-bomb and huge-image guards, and tokens and keys redacted from logs. The container runs as non-root with a read-only filesystem and memory/CPU limits.

## Quick start

```bash
git clone https://github.com/ytetemir-stack/customs-declarant-bot.git
cd customs-declarant-bot
cp .env.example .env          # TELEGRAM_BOT_TOKEN, ANTHROPIC_API_KEY, ALLOWED_USERS
bash deploy/run.sh            # build and run in a hardened container (non-root, read-only, limits)
```

Roll back to the previous version: `bash deploy/run.sh --rollback`. The script copies the `data` folder before every run and sizes the container to the server (CPU up to 1.5, memory up to half of RAM and at most 1.5 GB); override with `CPUS=1 MEMORY=1024m bash deploy/run.sh`.

Without Docker: `pip install -r requirements.txt && python bot.py` (WeasyPrint needs the Pango system libraries, see the `Dockerfile`).

All environment variables are described in [.env.example](.env.example).

## Admin commands

`/add ID amount` top up a balance · `/user ID` a client and their transactions · `/users` all clients · `/stats [days]` API spend, revenue, profit · `/report` daily report (also sent automatically at `REPORT_TIME`) · `/block ID` block a user · `/unblock ID` unblock · `/blocked` list.

Release history: [CHANGELOG.md](CHANGELOG.md).

## Disclaimer

The bot assists a customs broker; the final decision on classification and on filling in the declaration stays with the specialist.

## Author

Temirlan, [@ytetemir](https://t.me/ytetemir)
