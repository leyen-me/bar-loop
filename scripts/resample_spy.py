# -*- coding: utf-8 -*-
"""把 SPY 1 分钟盘中 K 线合成为 2 / 3 / 5 / 15 分钟 K 线，输出到 data/。

规则：
- 按交易日分别合成，时间桶从美东 09:30 开盘对齐（09:30, 09:30+tf, ...）。
- open=桶内第一根开盘，high=最高，low=最低，close=最后根收盘，volume/turnover=求和。
- 每根 K 线的时间戳为所在时间桶的起始时间（datetime_et / datetime_utc）。
- 仅盘中（09:30-15:59），半日市按实际根数合成；缺失的分钟（如个别日 15:30）不补，桶内其余分钟照常合成。

用法：
    python scripts/resample_spy.py
    python scripts/resample_spy.py --timeframes 2 5 15 --input data/SPY_1m_intraday.csv
"""
import argparse
import csv
import datetime as dt
import os
from decimal import Decimal

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
DEFAULT_INPUT = os.path.join(DATA_DIR, "SPY_1m_intraday.csv")
DEFAULT_TIMEFRAMES = (2, 3, 5, 15)

COLUMNS = ["datetime_et", "datetime_utc", "open", "high", "low", "close", "volume", "turnover"]
SESSION_OPEN_MIN = 9 * 60 + 30
SESSION_CLOSE_MIN = 16 * 60  # 不含


def resample(rows, tf):
    """rows: 1 分钟行（含 datetime_et/open/high/low/close/volume/turnover），返回 tf 分钟行列表。"""
    out = []
    cur = None

    def flush():
        if cur is not None:
            out.append([
                cur["dt_et"].isoformat(timespec="seconds"),
                cur["dt_utc"].isoformat(timespec="seconds").replace("+00:00", "Z"),
                cur["open"],
                cur["high"],
                cur["low"],
                cur["close"],
                cur["volume"],
                format(cur["turnover"], "f"),
            ])

    for r in rows:
        et = dt.datetime.fromisoformat(r["datetime_et"])
        minutes = et.hour * 60 + et.minute - SESSION_OPEN_MIN
        if not (0 <= minutes < SESSION_CLOSE_MIN - SESSION_OPEN_MIN):
            continue
        bucket = minutes // tf * tf
        if cur is None or cur["bucket"] != (et.date(), bucket):
            flush()
            start_et = dt.datetime.combine(et.date(), dt.time(9, 30), tzinfo=et.tzinfo) + dt.timedelta(minutes=bucket)
            cur = {
                "bucket": (et.date(), bucket),
                "dt_et": start_et,
                "dt_utc": start_et.astimezone(dt.timezone.utc),
                "open": r["open"],
                "high": r["high"],
                "low": r["low"],
                "close": r["close"],
                "volume": 0,
                "turnover": Decimal("0"),
            }
        if float(r["high"]) > float(cur["high"]):
            cur["high"] = r["high"]
        if float(r["low"]) < float(cur["low"]):
            cur["low"] = r["low"]
        cur["close"] = r["close"]
        cur["volume"] += int(r["volume"])
        cur["turnover"] += Decimal(r["turnover"])
    flush()
    return out


def resample_file(input_path, tf, output_path):
    with open(input_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    bars = resample(rows, tf)
    tmp = output_path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        w.writerows(bars)
    os.replace(tmp, output_path)
    return bars


def main():
    ap = argparse.ArgumentParser(description="合成 SPY 多周期盘中 K 线")
    ap.add_argument("--input", default=DEFAULT_INPUT, help="1 分钟 CSV 路径")
    ap.add_argument("--timeframes", nargs="+", type=int, default=list(DEFAULT_TIMEFRAMES), help="周期（分钟）")
    ap.add_argument("--out-dir", default=DATA_DIR, help="输出目录")
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    total_vol = None
    for tf in args.timeframes:
        out_path = os.path.join(args.out_dir, f"SPY_{tf}m_intraday.csv")
        bars = resample_file(args.input, tf, out_path)
        days = len({b[0][:10] for b in bars})
        vol = sum(int(b[6]) for b in bars)
        if total_vol is None:
            with open(args.input, newline="", encoding="utf-8") as f:
                total_vol = sum(int(r["volume"]) for r in csv.DictReader(f))
        flag = "OK" if vol == total_vol else f"MISMATCH (1m={total_vol})"
        print(f"{tf:>2}m: {len(bars):>7} bars / {days} days  volume={vol} [{flag}]  -> {out_path}")


if __name__ == "__main__":
    main()
