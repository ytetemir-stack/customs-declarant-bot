# Changelog

All notable changes to this project. Versions follow [Semantic Versioning](https://semver.org/).

## v1.2.1 (2026-12-11)

### Fixed
- **The container did not start on a 1-CPU server.** `deploy/run.sh` passed `--cpus 1.5`, which Docker rejects when the server has fewer CPUs. The script now sizes limits to the server: CPU is 1.5 on servers with 2+ cores and the core count otherwise; memory is half of the server's RAM, capped at 1.5 GB. Both can still be set by hand with `CPUS` and `MEMORY`, and the script prints the values it uses.
- **Rollback kept the wrong image after a failed run.** `run.sh` now saves the image the bot is actually running as `:prev`, not the last one built, so running the script again after an error no longer overwrites the working version.

## v1.2.0 (2026-12-11)

### Changed
- **Exchange rates** now come from [`nbrk`](https://pypi.org/project/nbrk/), the open-source PyPI package for National Bank of Kazakhstan rates. The bot's own module is renamed to `nbk_rates.py` and keeps only message formatting and date parsing. Rates and fallback to the previous working day work as before.

### Fixed
- A falling rate showed a double minus (`▼ -2.25`); it now reads `▼ 2.25`.

## v1.1.0 (2026-12-11)

### Security
- **Flood protection**: more than 30 messages or button presses a minute (a photo album counts as one) gets a warning. Three overruns within an hour mute the user for 60 minutes and alert the owner in Telegram with a ready-made `/block` command. Limits are configurable (`RATE_PER_MIN`, `AUTOBLOCK_MIN`).
- **Persistent block list**: `/block ID [reason]`, `/unblock ID` and `/blocked` for the owner. Stored in its own SQLite table next to billing.
- **Claude request limits**: one Claude job at a time per user and at most 3 in parallel for the whole bot (`AI_PARALLEL`); the rest wait in a queue with a notice. The check runs before billing, so a rejected request is never charged and queued data is not lost.
- **Private chats only**: the bot ignores groups and channels.
- **Input limits**: ZIP bombs are rejected (up to 100 files, 150 MB unpacked, compression ratio check), images above ~100 megapixels are refused, text extracted from one file is capped at 300k characters, and a single accumulated request is capped at 30 parts and 28 MB. File parsing runs in a worker thread so one large upload does not freeze the bot for others.
- **No secrets in logs**: the bot token and the Claude API key are redacted from every log line, tracebacks included. Users no longer see raw internal error text.
- **Hardened container**: runs as an unprivileged user (uid 10001) with a read-only filesystem, all capabilities dropped, `no-new-privileges`, memory/CPU/process limits and log rotation. `deploy/run.sh` builds, backs up `data/`, restarts the container and supports `--rollback`.

### Added
- **CI**: every push and pull request runs `ruff` and a Docker image build with an import smoke test.

### Unchanged
- Billing, models and the web search used for HS code lookup work exactly as before.

## v1.0.0 (2026-12-10)

First public release. The bot is live: [@declarantkz_bot](https://t.me/declarantkz_bot).

### Added
- 📄 Translation of Chinese documents (photos, PDF, Excel, Word) into a PDF that keeps the original layout; 🔍 translation + analysis with a summary and a discrepancy check.
- 🔎 EAEU HS code (TN VED) lookup and verification, cross-checked against reference sources with web search.
- 📝 Box 31 goods description text for the customs declaration.
- 🗂 Document package splitting into separate files, with an inventory for box 44 and a cross-check of the documents.
- ✅ Customs declaration draft check and 📋 declaration data in Excel.
- 🧮 Duty and tax calculation and 💱 National Bank of Kazakhstan exchange rates.
- 👤 Account with a balance in tenge and pay-per-use billing, daily report to the owner.
