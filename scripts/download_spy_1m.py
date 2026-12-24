# -*- coding: utf-8 -*-
"""下载 SPY 在长桥可提供的最早日期至今的 1 分钟盘中 K 线，保存为 CSV。

- 仅盘中（美东 09:30-15:59，TradeSessions.Intraday），不含盘前盘后。
- 长桥 1 分钟 K 线最早只到 2023-12-01，更早会报 301600。
- 自动处理长桥环境（国际站地址 / 本机代理），可被已有环境变量覆盖。
"""
import csv
import datetime as dt
import os
import socket
import sys
import time
from zoneinfo import ZoneInfo

# ---- 环境准备：必须在创建 Config 之前设置 ----
def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


GLOBAL_ENDPOINTS = {
    "LONGPORT_HTTP_URL": "https://openapi.longportapp.com",
    "LONGPORT_QUOTE_WS_URL": "wss://openapi-quote.longportapp.com/v2",
    "LONGPORT_TRADE_WS_URL": "wss://openapi-trade.longportapp.com/v2",
}
for k, v in GLOBAL_ENDPOINTS.items():
    os.environ.setdefault(k, v)
if not os.environ.get("HTTPS_PROXY") and _port_open("127.0.0.1", 7897):
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7897"
os.environ.pop("NO_PROXY", None)

from longport.openapi import (  # noqa: E402
    AdjustType,
    Config,
    Period,
    QuoteContext,
    TradeSessions,
)

SYMBOL = "SPY.US"
START = dt.datetime(2023, 12, 1, tzinfo=dt.timezone.utc)  # 长桥 1 分钟数据最早起点
WINDOW = dt.timedelta(days=2)                             # 2 天窗口 <= 780 根，低于单次 1000 根上限
HK = dt.timezone(dt.timedelta(hours=8))
ET = ZoneInfo("America/New_York")
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
OUT = os.path.join(DATA_DIR, "SPY_1m_intraday.csv")


def fetch_window(ctx, start, end, retries=6):
    for attempt in range(retries):
        try:
            return ctx.history_candlesticks_by_date(
                SYMBOL, Period.Min_1, AdjustType.NoAdjust, start, end, TradeSessions.Intraday
            )
        except Exception as ex:
            msg = str(ex)
            # 限频 / 临时网络错误：退避重试
            if attempt < retries - 1 and any(k in msg for k in ("rate", "limit", "301604", "IO error", "timeout", "Connect", "429")):
                wait = 2 ** attempt
                print(f"  retry in {wait}s: {msg[:120]}", flush=True)
                time.sleep(wait)
                continue
            raise
    return []


def main():
    ctx = QuoteContext(Config.from_apikey_env())
    end = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    rows = {}  # utc datetime -> row
    n_win = int((end - START) / WINDOW) + 1
    t0 = time.time()
    s = START
    i = 0
    while s < end:
        i += 1
        e = min(s + WINDOW, end)
        for c in fetch_window(ctx, s, e):
            # SDK 返回的 naive 时间戳是香港时间(UTC+8)
            ts_utc = c.timestamp.replace(tzinfo=HK).astimezone(dt.timezone.utc)
            et = ts_utc.astimezone(ET)
            mins = et.hour * 60 + et.minute
            if et.weekday() >= 5 or not (9 * 60 + 30 <= mins < 16 * 60):
                continue  # 双保险：只要盘中
            rows[ts_utc] = (
                et.isoformat(timespec="seconds"),
                ts_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                c.open, c.high, c.low, c.close, c.volume, c.turnover,
            )
        if i % 20 == 0 or e >= end:
            print(f"[{i}/{n_win}] {s.date()} -> {e.date()}  bars={len(rows)}  {time.time()-t0:.0f}s", flush=True)
        s = e

    keys = sorted(rows)
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["datetime_et", "datetime_utc", "open", "high", "low", "close", "volume", "turnover"])
        for k in keys:
            w.writerow(rows[k])
    os.replace(tmp, OUT)

    first_et = dt.datetime.fromisoformat(rows[keys[0]][0])
    last_et = dt.datetime.fromisoformat(rows[keys[-1]][0])
    days = len({rows[k][0][:10] for k in keys})
    print(f"\nSaved {len(keys)} bars / {days} trading days -> {OUT}")
    print(f"Range (ET): {first_et} .. {last_et}")


if __name__ == "__main__":
    sys.exit(main())
