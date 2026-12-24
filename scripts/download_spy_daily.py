# -*- coding: utf-8 -*-
"""下载 SPY 日线（常规时段）到 data/SPY_daily.csv，用作模拟盘的“前几个交易日”背景。

用法：python scripts/download_spy_daily.py [--start 2020-01-01]
"""
import argparse
import csv
import datetime as dt
import os
import socket
import time

# ---- 长桥环境（与 download_spy_1m.py 相同；已设置的环境变量优先）----
def _port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


for _k, _v in {
    "LONGPORT_HTTP_URL": "https://openapi.longportapp.com",
    "LONGPORT_QUOTE_WS_URL": "wss://openapi-quote.longportapp.com/v2",
    "LONGPORT_TRADE_WS_URL": "wss://openapi-trade.longportapp.com/v2",
}.items():
    os.environ.setdefault(_k, _v)
if not os.environ.get("HTTPS_PROXY") and _port_open("127.0.0.1", 7897):
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7897"
os.environ.pop("NO_PROXY", None)

from longport.openapi import AdjustType, Config, Period, QuoteContext, TradeSessions  # noqa: E402

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(PROJECT_ROOT, "data", "SPY_daily.csv")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2020-01-01")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    ctx = QuoteContext(Config.from_apikey_env())
    start = dt.datetime.fromisoformat(args.start).replace(tzinfo=dt.timezone.utc)
    end = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)

    bars = {}
    s = start
    while s < end:
        e = min(s + dt.timedelta(days=365), end)
        for attempt in range(5):
            try:
                cs = ctx.history_candlesticks_by_date("SPY.US", Period.Day, AdjustType.NoAdjust, s, e, TradeSessions.Intraday)
                break
            except Exception as ex:
                if attempt == 4:
                    raise
                print("retry:", str(ex)[:120], flush=True)
                time.sleep(2 ** attempt)
        for c in cs:
            bars[c.timestamp.date().isoformat()] = (
                c.open, c.high, c.low, c.close, c.volume, c.turnover,
            )
        print(f"{s.date()} -> {e.date()}: {len(cs)} bars, total {len(bars)}", flush=True)
        s = e

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "open", "high", "low", "close", "volume", "turnover"])
        for d in sorted(bars):
            w.writerow([d, *bars[d]])
    os.replace(tmp, args.out)
    print(f"Saved {len(bars)} daily bars -> {args.out}")


if __name__ == "__main__":
    main()
