# ApexHunter 2.0

Institutional multi-asset MetaTrader 5 trading system engineered for prop-firm challenges and funded payout cycles.

---

## Architecture

| Component | Module | Specification |
| :--- | :--- | :--- |
| **DC Pure V2 (`v2.0`)** | `apexhunter/core/dc_pure_v2.py` | `XAUUSD`, `NAS100`, `US30` (`M5 + 1H`, causal `shift(1)`, `BE@1.2R → +0.4R`, `TP2 = 2.5R`) |
| **LK Forex (`WCRT MC3`)** | `apexhunter/core/lk_forex.py` | `EURUSD`, `GBPUSD`, `AUDUSD`, `USDJPY`, `USDCAD`, `AUDJPY` (`M5 + M15`, Weekly CRT + Asia ADR, `2.5R / 4.5R / 7.5R` + `+0.5R` BE) |
| **Risk Guardian** | `apexhunter/core/risk_guardian.py` | `1.0%` dynamic risk, `4.0%` Daily CB + Emergency Equity Flatten (`00:00` MT5 Server Auto-DST `GMT+2/3`), `8.5%` Floor CB (`0.20%` recovery), `10.0%` Hard Floor |
| **News Guardian** | `apexhunter/core/news_guardian.py` | Forex Factory High-Impact JSON feed, auto-currency mapping, `15m before → 15m after` entry embargo |
| **Dynamic Spread Guardian** | `apexhunter/core/spread_guardian.py` | Broker-agnostic `2.5×` live rolling median + `25%` 5M ATR + `30%` SL ratio |
| **Market Regime Guardian** | `apexhunter/core/regime_guardian.py` | Zero-lookahead 1H adaptive exposure: `1.25×` Prime Trend @ HWM, `0.50×` at `-2.0%` daily DD, `0.00×` pause after `3` consecutive losses |
| **Symbol Resolver** | `apexhunter/core/asset_handler.py` | 4-stage semantic broker symbol resolver + MT5 Market Watch activation |
| **Audit & Reconciler** | `apexhunter/core/audit_logger.py`, `nightly_reconciler.py` | Daily CSV/log stream + automatic `21:05 UTC` market-close bug detector |
| **Remote Notifications** | `apexhunter/core/notifier.py` | Non-blocking Telegram & Discord alerts (Entries, BE/Partials, Closes, Daily Summary, CBs, Milestones, News Shield, Nightly Audit) |
| **Control Center CLI** | `apexhunter/cli.py`, `run_apexhunter.py` | Rich interactive dashboard, prop-firm phase manager, Telegram/Discord setup `[5]`, economic calendar viewer |

---

## Verified 2026 Real-Tick Benchmark (`$5,000` Prop Account, `1.0%` Dynamic Risk, `4%` Daily CB)

- **DC Pure V2 (`+0.4R` BE):** `168` trades | `61.3%` WR | PF `2.34` | `+74.23R`
- **LK Forex (`M5 + M15`):** `206` trades | `42.7%` WR | PF `2.14` | `+134.45R`
- **Combined (`ApexHunter 2.0`):** `374` trades | `+208.68R` | **`0 / 9` breaches** (Jan–Sep starts) | **`6.37%` Max DD** | **`$5,969.34` avg payout**

---

## Plug-and-Play VPS Setup

```powershell
# 1. Clone and install dependencies (includes tzdata for automatic Windows DST handling)
git clone https://github.com/RyzEnHunTer/ApexHunter-2.0.git
cd ApexHunter-2.0
pip install -r requirements.txt

# 2. Verify all unit & zero-lookahead tests pass
python -m unittest discover -s apexhunter/tests -v

# 3. Launch (with MetaTrader 5 open and logged in)
python run_apexhunter.py              # Interactive Institutional Control Center
python run_apexhunter.py --live       # Unattended 24/7 VPS live mode
python run_apexhunter.py --reconcile  # On-demand End-of-Day reconciliation
```
