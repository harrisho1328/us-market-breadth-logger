# -*- coding: utf-8 -*-
"""
Daily US Market Breadth Shadow Logger (Pure Python Stdlib — Zero pip install)
=============================================================================
Designed for GitHub Actions free scheduled workflow (22:30 UTC Mon-Fri = 06:30 HKT Tue-Sat).
Appends/updates 24 daily market breadth columns in `breadth_daily.csv` right next to this script.

CLI options:
  --dry-run   Fetch & print JSON only (do not create/modify breadth_daily.csv)
  --force     Skip weekend / US holiday duplicate guard (for manual testing)
"""

import argparse
import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

TV_SCANNER_URL = "https://scanner.tradingview.com/america/scan"
CSV_PATH = Path(__file__).resolve().parent / "breadth_daily.csv"

HEADERS = [
    "us_trade_date",
    "nyse_nh_all",
    "nyse_nl_all",
    "nasd_nh_all",
    "nasd_nl_all",
    "all_nh",
    "all_nl",
    "all_ratio_1d_pct",
    "all_ratio_5d_pct",
    "all_ratio_10d_pct",
    "gate_shadow_signal",
    "liq_universe_cnt",
    "liq_nh",
    "liq_nl",
    "liq_ratio_1d_pct",
    "liq_ratio_10d_pct",
    "liq_up_4pct",
    "liq_dn_4pct",
    "liq_above_20ma_pct",
    "tv_momo_cnt",
    "spy_close",
    "spy_chg_pct",
    "spy_volume",
    "recorded_at_hkt",
]


def _get_ny_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        # Fallback US Eastern DST calculation (2nd Sun Mar -> 1st Sun Nov)
        utc_now = datetime.now(timezone.utc)
        y = utc_now.year
        mar1 = datetime(y, 3, 1, tzinfo=timezone.utc)
        dst_start = mar1 + timedelta(days=((6 - mar1.weekday()) % 7) + 7, hours=7)
        nov1 = datetime(y, 11, 1, tzinfo=timezone.utc)
        dst_end = nov1 + timedelta(days=((6 - nov1.weekday()) % 7), hours=6)
        offset = -4 if dst_start <= utc_now < dst_end else -5
        return utc_now.astimezone(timezone(timedelta(hours=offset)))


def _get_hkt_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Hong_Kong"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=8)))


def _tv_post(payload, retries=2):
    body = json.dumps(payload).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/",
        "Accept": "application/json, text/plain, */*",
    }
    last_err = ""
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(TV_SCANNER_URL, data=body, headers=req_headers, method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
                last_err = f"HTTP {resp.status}"
        except urllib.error.HTTPError as e:
            snippet = ""
            try:
                snippet = e.read().decode("utf-8", errors="ignore")[:200].replace("\n", " ")
            except Exception:
                pass
            last_err = f"HTTP {e.code} ({e.reason}): {snippet}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if attempt < retries:
            time.sleep(2.0)
    raise RuntimeError(f"TradingView Scanner API 呼叫失敗 — {last_err}")


def _tv_count(filters):
    data = _tv_post({
        "filter": filters,
        "options": {"lang": "en"},
        "markets": ["america"],
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": ["name"],
        "range": [0, 1],
    })
    return int(data.get("totalCount") or 0)


def _fetch_spy_snapshot():
    data = _tv_post({
        "symbols": {"tickers": ["AMEX:SPY"]},
        "columns": ["close", "change", "volume"],
    })
    rows = data.get("data") or []
    if not rows or not rows[0].get("d") or len(rows[0]["d"]) < 3:
        raise RuntimeError("無法取得 AMEX:SPY 收盤快照（用於假日防重複驗證）")
    d = rows[0]["d"]
    return {
        "close": float(d[0] or 0.0),
        "chg_pct": float(d[1] or 0.0),
        "volume": float(d[2] or 0.0),
    }


def _round_pct(num, den):
    return round((num / den) * 100.0, 1) if den > 0 else 0.0


def fetch_daily_metrics():
    spy = _fetch_spy_snapshot()

    # 組 1：全市場普通股對齊口徑（對齊 22 年 INDEX:MA* 回測）
    def base_all(exch):
        return [
            {"left": "exchange", "operation": "equal", "right": exch},
            {"left": "type", "operation": "equal", "right": "stock"},
            {"left": "subtype", "operation": "equal", "right": "common"},
            {"left": "is_primary", "operation": "equal", "right": True},
            {"left": "SMA200", "operation": "greater", "right": 0},
        ]

    nyse_nh_all = _tv_count(base_all("NYSE") + [{"left": "high", "operation": "egreater", "right": "price_52_week_high"}])
    nyse_nl_all = _tv_count(base_all("NYSE") + [{"left": "low", "operation": "eless", "right": "price_52_week_low"}])
    nasd_nh_all = _tv_count(base_all("NASDAQ") + [{"left": "high", "operation": "egreater", "right": "price_52_week_high"}])
    nasd_nl_all = _tv_count(base_all("NASDAQ") + [{"left": "low", "operation": "eless", "right": "price_52_week_low"}])

    # 組 2：機構流通股純淨口徑（約 2,750 隻，排除低價仙股與冷門股）
    base_liq = [
        {"left": "exchange", "operation": "in_range", "right": ["NYSE", "NASDAQ"]},
        {"left": "type", "operation": "equal", "right": "stock"},
        {"left": "subtype", "operation": "equal", "right": "common"},
        {"left": "is_primary", "operation": "equal", "right": True},
        {"left": "close", "operation": "egreater", "right": 5},
        {"left": "average_volume_10d_calc", "operation": "egreater", "right": 100000},
    ]
    liq_universe_cnt = _tv_count(base_liq)
    liq_nh = _tv_count(base_liq + [
        {"left": "SMA200", "operation": "greater", "right": 0},
        {"left": "high", "operation": "egreater", "right": "price_52_week_high"},
    ])
    liq_nl = _tv_count(base_liq + [
        {"left": "SMA200", "operation": "greater", "right": 0},
        {"left": "low", "operation": "eless", "right": "price_52_week_low"},
    ])
    liq_up_4 = _tv_count(base_liq + [
        {"left": "change", "operation": "egreater", "right": 4},
        {"left": "volume", "operation": "egreater", "right": 100000},
    ])
    liq_dn_4 = _tv_count(base_liq + [
        {"left": "change", "operation": "eless", "right": -4},
        {"left": "volume", "operation": "egreater", "right": 100000},
    ])
    liq_abv_20 = _tv_count(base_liq + [
        {"left": "close", "operation": "greater", "right": "SMA20"},
    ])

    # 組 3：TradingView 動能選股器每日家數（對齊 auto_weekly_runner.py）
    tv_momo_cnt = _tv_count([
        {"left": "is_primary", "operation": "equal", "right": True},
        {"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
        {"left": "typespecs", "operation": "has_none_of", "right": ["etf", "fund"]},
        {"left": "close", "operation": "egreater", "right": "SMA200"},
        {"left": "market_cap_basic", "operation": "egreater", "right": 2000000000},
        {"left": "beta_1_year", "operation": "greater", "right": 0.99},
        {"left": "Value.Traded|1M", "operation": "greater", "right": 900000000},
    ])

    return {
        "spy": spy,
        "nyse_nh_all": nyse_nh_all,
        "nyse_nl_all": nyse_nl_all,
        "nasd_nh_all": nasd_nh_all,
        "nasd_nl_all": nasd_nl_all,
        "liq_universe_cnt": liq_universe_cnt,
        "liq_nh": liq_nh,
        "liq_nl": liq_nl,
        "liq_up_4pct": liq_up_4,
        "liq_dn_4pct": liq_dn_4,
        "liq_above_20ma_pct": _round_pct(liq_abv_20, liq_universe_cnt),
        "tv_momo_cnt": tv_momo_cnt,
    }


def _read_existing_rows(csv_path):
    if not csv_path.exists():
        return []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader)


def _write_rows(csv_path, rows):
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Daily US Market Breadth Shadow Logger")
    parser.add_argument("--dry-run", action="store_true", help="Fetch & print only without writing CSV")
    parser.add_argument("--force", action="store_true", help="Ignore weekend/holiday guard")
    args = parser.parse_args()

    ny_now = _get_ny_now()
    hkt_now = _get_hkt_now()
    ny_date_str = ny_now.strftime("%Y-%m-%d")
    hkt_str = hkt_now.strftime("%Y-%m-%d %H:%M")

    if not args.force and ny_now.weekday() >= 5:
        print(f"[SKIP] NY weekend ({ny_date_str}, weekday={ny_now.weekday()})")
        return 0

    m = fetch_daily_metrics()
    all_nh = m["nyse_nh_all"] + m["nasd_nh_all"]
    all_nl = m["nyse_nl_all"] + m["nasd_nl_all"]
    all_ratio_1d = _round_pct(all_nh, all_nh + all_nl)
    liq_ratio_1d = _round_pct(m["liq_nh"], m["liq_nh"] + m["liq_nl"])

    existing = _read_existing_rows(CSV_PATH)
    mode = "DRY_RUN" if args.dry_run else "APPENDED"
    history = existing

    if existing:
        last = existing[-1]
        last_date = str(last.get("us_trade_date") or "").strip()
        try:
            last_spy_close = float(last.get("spy_close") or 0.0)
            last_spy_chg = float(last.get("spy_chg_pct") or 0.0)
            last_spy_vol = float(last.get("spy_volume") or 0.0)
            last_all_nh = int(float(last.get("all_nh") or -1))
            last_all_nl = int(float(last.get("all_nl") or -1))
        except ValueError:
            last_spy_close, last_spy_chg, last_spy_vol = 0.0, 0.0, 0.0
            last_all_nh, last_all_nl = -1, -1

        same_price = (
            abs(last_spy_close - round(m["spy"]["close"], 2)) < 0.005
            and abs(last_spy_chg - round(m["spy"]["chg_pct"], 2)) < 0.015
        )
        vol_rel_diff = abs(last_spy_vol - m["spy"]["volume"]) / max(last_spy_vol, 1.0)
        same_vol_or_breadth = (vol_rel_diff < 0.01) or (all_nh == last_all_nh and all_nl == last_all_nl)

        if last_date == ny_date_str:
            mode = "DRY_RUN" if args.dry_run else "UPDATED"
            history = existing[:-1]
        elif (
            not args.force
            and m["spy"]["volume"] > 0
            and same_price
            and same_vol_or_breadth
        ):
            print(
                f"[SKIP] US holiday detected (SPY unchanged: close={m['spy']['close']:.2f}, "
                f"chg={m['spy']['chg_pct']:.2f}%, vol_diff={vol_rel_diff*100:.2f}%, "
                f"NH/NL={all_nh}/{all_nl})"
            )
            return 0

    def _sum_col(rows, col):
        total = 0.0
        for r in rows:
            try:
                total += float(r.get(col) or 0.0)
            except ValueError:
                pass
        return total

    tail4 = history[-4:]
    tail9 = history[-9:]
    sum_nh_5 = _sum_col(tail4, "all_nh") + all_nh
    sum_nl_5 = _sum_col(tail4, "all_nl") + all_nl
    sum_nh_10 = _sum_col(tail9, "all_nh") + all_nh
    sum_nl_10 = _sum_col(tail9, "all_nl") + all_nl
    liq_nh_10 = _sum_col(tail9, "liq_nh") + m["liq_nh"]
    liq_nl_10 = _sum_col(tail9, "liq_nl") + m["liq_nl"]

    all_ratio_5d = _round_pct(sum_nh_5, sum_nh_5 + sum_nl_5)
    all_ratio_10d = _round_pct(sum_nh_10, sum_nh_10 + sum_nl_10)
    liq_ratio_10d = _round_pct(liq_nh_10, liq_nh_10 + liq_nl_10)
    total_days = len(history) + 1

    if total_days < 10:
        gate_signal = f"⏳ 暖機中 ({total_days}/10天)"
    elif all_ratio_10d >= 50.0:
        gate_signal = "🟢 OPEN (≥50%)"
    elif all_ratio_10d >= 34.0:
        gate_signal = "🟡 BUFFER (34–49%)"
    else:
        gate_signal = "🔴 CLOSED (<34%)"

    row = {
        "us_trade_date": ny_date_str,
        "nyse_nh_all": m["nyse_nh_all"],
        "nyse_nl_all": m["nyse_nl_all"],
        "nasd_nh_all": m["nasd_nh_all"],
        "nasd_nl_all": m["nasd_nl_all"],
        "all_nh": all_nh,
        "all_nl": all_nl,
        "all_ratio_1d_pct": all_ratio_1d,
        "all_ratio_5d_pct": all_ratio_5d,
        "all_ratio_10d_pct": all_ratio_10d,
        "gate_shadow_signal": gate_signal,
        "liq_universe_cnt": m["liq_universe_cnt"],
        "liq_nh": m["liq_nh"],
        "liq_nl": m["liq_nl"],
        "liq_ratio_1d_pct": liq_ratio_1d,
        "liq_ratio_10d_pct": liq_ratio_10d,
        "liq_up_4pct": m["liq_up_4pct"],
        "liq_dn_4pct": m["liq_dn_4pct"],
        "liq_above_20ma_pct": m["liq_above_20ma_pct"],
        "tv_momo_cnt": m["tv_momo_cnt"],
        "spy_close": round(m["spy"]["close"], 2),
        "spy_chg_pct": round(m["spy"]["chg_pct"], 2),
        "spy_volume": int(round(m["spy"]["volume"])),
        "recorded_at_hkt": hkt_str,
    }

    if not args.dry_run:
        new_rows = history + [row]
        new_rows.sort(key=lambda r: str(r.get("us_trade_date") or "").strip())
        _write_rows(CSV_PATH, new_rows)
        print(f"[OK] {mode} -> {CSV_PATH.name} (total_rows={len(new_rows)})")
    else:
        print("[OK] DRY_RUN (CSV not modified)")

    print(json.dumps(row, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
