<div align="center">

<img src="web/src/assets/ledger-logo.png" width="76" alt="OpenTradeLedger Logo" />

# OpenTradeLedger · 交易账本

**A self-hosted, read-only trading ledger for reconciling trades, fees, funding payments, and P&L across crypto exchanges.**

**Exchange API access is read-only.** When you create an API key, enable only read permissions. Credentials added in Settings are encrypted and stored only on the computer or NAS running your ledger. During sync, the ledger sends the API key, signature, and other required authentication fields to the corresponding exchange to read balances, trades, and account history.

[![CI](https://github.com/KoalaPro/OpenTradeLedger/actions/workflows/ci.yml/badge.svg)](https://github.com/KoalaPro/OpenTradeLedger/actions/workflows/ci.yml)
[![Docker GHCR](https://github.com/KoalaPro/OpenTradeLedger/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/KoalaPro/OpenTradeLedger/pkgs/container/opentradeledger)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![React 19 + Vite](https://img.shields.io/badge/Frontend-React%2019%20%2B%20Tailwind%20v4-38BDF8.svg)](web/package.json)
[![Read-only exchange access](https://img.shields.io/badge/Exchange%20access-Read--only-10B981.svg)](backend/src/opentradeledger/security/readonly_guard.py)

[简体中文主文档 (README.md)](README.md) · [Architecture Reference](docs/PROJECT.md) · [Releases](https://github.com/KoalaPro/OpenTradeLedger/releases) · [Contributing Guide](CONTRIBUTING.md)

</div>

**v1.4.50** · Redesigned the Wallet Details modal with an account-first stablecoin & sub-wallet layout (supplementing isolated futures USDT margin without double-counting unified accounts, plus By Asset view and dust filtering), fixed Gate emptied-subaccount EOD snapshot updates so internal transfers never appear as daily profit, and widened Gate stock-token rebate batch grouping to prevent split-second payout misses. [Release notes](https://github.com/KoalaPro/OpenTradeLedger/releases/tag/v1.4.50)

---

## Live Demo & Screenshots

> All videos and screenshots below are captured in built-in **Demo Mode** using 100% synthetic data.

<div align="center">

[![OpenTradeLedger Live Demo](docs/screenshots/demo-preview.gif)](docs/demo/opentradeledger-demo.mp4)

**[🎬 Watch / Download Full HD Demo Video (MP4 · 1600×1000)](docs/demo/opentradeledger-demo.mp4)**

</div>

### Overview — Hairline Ledger Layout, Multi-Exchange Holdings & `0.00 U` Closed-Loop Reconciliation (Obsidian Dark)
![OpenTradeLedger Overview Dark](docs/screenshots/overview-dark.png)

### Entry and exit fees
![Trade details showing entry and exit fees, maker or taker rates, and rebates](docs/screenshots/trades-per-leg-fees.png)

### 11 Read-Only Venues — Multi-Account Isolation & Keyless Hyperliquid `0x` Sub-Account Discovery
![OpenTradeLedger 11 Venues Settings](docs/screenshots/settings-11-venues.png)

### Multi-Theme, Bilingual, Live GBP FX & Asset Structure Modal (Minimal Light EN)
![OpenTradeLedger Overview Light EN GBP](docs/screenshots/overview-light-en-gbp.png)

---

## Key Capabilities

- **Closed-Loop Accounting (`0.00 U` Drift Check) & Verifiable Principal Basis**: Automatically reconciles `Opening Equity + Net Transfers + Realized PnL + Fees/Rebates + Funding + Unrealized PnL = Current Equity` per account partition, tracks cumulative fiat purchases separately from net principal, and discloses per-account principal evidence and verified PnL subtotals whenever historical transfer coverage is incomplete.
- **Entry and exit fees.** Review maker and taker fees, effective rates in basis points, settled rebates, and BNB or MX discounts where the exchange provides them. Partial exits stay under the same position. Expand its timeline to check each fill and its fees.
- **Historical Statement File Import & Two-Layer Deduplication (All 11 Exchanges)**: Because most exchange APIs restrict historical orders and closed positions to 90–180 days, Settings includes a built-in **Import Statements** workflow with zero-dependency `.csv` / `.tsv` / `.xlsx` (including multi-row banners and localized units) and nested `.zip` parsing:
  - **UID Guard & API-First Dedup**: Verifies in-file/filename UID against the target account to prevent cross-account mixing, deduplicates by exact ID + semantic fingerprint (existing API records always take precedence), shows a two-step preview before commit, and supports one-click per-batch rollback.
  - **Transparent Fee & Rebate Accounting**: Effective fee rates are derived from imported fills (preserving Maker/Taker roles and historical USD valuation for BNB/platform-token fees). Actual rebate amounts and rebate percentages require importing account bills/statements that contain rebate credits (e.g., Binance `Referee Commission` or Bitget rebate ledger entries); position-only exports or rebates paid to an external referrer account do not contain rebate rows and are never fabricated with guessed rates.
  - **Format & Timezone Notes**: Check the preview date range (default `UTC+8`, switchable to `UTC+0`) and duplicate count before committing when overlapping with API history.
- **11 Independent Read-Only Exchanges + Same-Venue Multi-Account**: Built-in support for **Binance**, **OKX (v5)**, **Bybit (v5)**, **Gate**, **Bitget (UTA)**, **MEXC**, **Hyperliquid (Keyless `0x` + Sub-Account Auto-Discovery)**, **KuCoin**, **BingX**, **HTX**, and **EasiCoin**, with remote UID deduplication (`DUPLICATE_ACCOUNT_UID`), `Main` / `Sub` role badges, and archive-on-disconnect support.
- **Public Copy-Trading Radar & Consolidated Bark Alerts**: Keyless public lead-trader monitor supporting profile URLs, portfolio IDs, and Binance App share short-links; displays AUM, copier assets, and lead margin balance alongside cursor-paginated inferred live positions, disclosed or historical leverage estimates, margin return %, and 14-day settled position cards with exit-order drill-down. Sends instant iOS Bark slot alarms and consolidates position alerts to first reduction plus final settlement.
- **Bark alerts for your own trades.** When enabled, Bark groups newly recorded reductions and closes into one alert per account per sync. Opening trades, additions, the initial history import, and repeat syncs stay silent.
- **Read-only exchange access.** The adapters restrict requests to read-only endpoints. Hyperliquid uses `POST /info` with an explicit list of allowed query types to look up a public wallet address.
- **Local storage and NAS updates.** The app encrypts exchange credentials with Fernet, restricts the vault file to its owner, and uses `scrypt` for the local access password. Browser-based updates verify the package’s SHA-256 checksum.

---

## Quick Start

### Docker Compose

```bash
curl -fsSLO https://raw.githubusercontent.com/KoalaPro/OpenTradeLedger/main/docker-compose.yml
docker compose up -d
```

Open **http://127.0.0.1:8012** to explore Demo Mode immediately, or see [README.md](README.md) for full NAS GUI deployment instructions.

### Run from source

Install Python 3.11 or later, Node.js 22 and npm. The commands below use a macOS or Linux shell.

1. Download **Source code (zip)** from the latest stable release. Extract the archive and enter the directory containing `pyproject.toml` and `web/`. For example, use `cd OpenTradeLedger-1.4.20` if that is the extracted folder name. The `opentradeledger-ota.tar.gz` asset is for upgrading an existing installation through Settings. [Download the release source](https://github.com/KoalaPro/OpenTradeLedger/releases/latest)
2. To use the main branch with Git, obtain the source and enter the project directory with these commands.

```bash
git clone https://github.com/KoalaPro/OpenTradeLedger.git
cd OpenTradeLedger
```

3. From the project directory, install the backend, build the frontend and start the demo.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
(cd web && npm ci && npm run build)
python scripts/run_server.py --demo --host 127.0.0.1 --port 8012
```

4. Leave the terminal running and open the ledger in a browser on the same computer. If you choose another port at startup, use that port in the address. [Open the local ledger](http://127.0.0.1:8012)

To start a personal ledger directly, stop the demo with `Ctrl+C` and run the following from the same directory. Settings, encrypted credentials and history are stored in `./data`.

```bash
python scripts/run_server.py --host 127.0.0.1 --port 8012 --data-dir ./data
```

---

## License

MIT License — see [LICENSE](LICENSE).
