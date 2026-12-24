# -*- coding: utf-8 -*-
"""用已保存的模拟盘产物重新生成收盘复盘 summary.md（不重跑交易，不影响已有结果）。

用法：
    python scripts/write_summary.py --run runs/2023-12-01_3m_gpt-4o-mini_agent
    python scripts/write_summary.py --run runs/xxx --max-tokens 8192
"""
import argparse
import csv
import json
import os
import sys
from types import SimpleNamespace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from sim.config import setup_utf8_stdio  # noqa: E402
from sim.env import Dataset  # noqa: E402
from sim.llm import LLMClient  # noqa: E402
from sim.prompt import build_summary_messages  # noqa: E402


def main():
    setup_utf8_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True, help="运行目录，如 runs/2023-12-01_3m_...")
    ap.add_argument("--model", default=None)
    ap.add_argument("--max-tokens", type=int, default=16384)
    ap.add_argument("--temperature", type=float, default=0.0)
    args = ap.parse_args()

    run_dir = args.run
    with open(os.path.join(run_dir, "decisions.jsonl"), encoding="utf-8") as f:
        recs = [json.loads(l) for l in f if l.strip()]
    with open(os.path.join(run_dir, "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)
    with open(os.path.join(run_dir, "trades.csv"), newline="", encoding="utf-8") as f:
        trades = []
        for r in csv.DictReader(f):
            t = dict(r)
            for k in ("no", "qty", "gross_pnl", "fees", "net_pnl"):
                t[k] = float(t[k]) if k in ("gross_pnl", "fees", "net_pnl") else int(t[k])
            for k in ("entry_price", "exit_price"):
                t[k] = float(t[k])
            for k in ("stop_loss", "take_profit"):
                t[k] = float(t[k]) if t.get(k) not in ("", None) else None
            trades.append(t)

    date = meta["date"]
    tf = meta["params"]["timeframe"]
    bars = Dataset(tf=tf).day(date)
    actions = [{
        "idx": r["idx"], "time": r["time_et"], "action": r["decision"].get("action"),
        "ok": r.get("accepted", True), "msg": r.get("env_msg", ""),
        "reason": r["decision"].get("reason", ""), "decision": r["decision"],
    } for r in recs]

    env = SimpleNamespace(capital=float(meta["params"]["capital"]), total_fees=float(meta["metrics"]["total_fees"]), trades=trades)

    llm = LLMClient(model=args.model, temperature=args.temperature, max_tokens=args.max_tokens, timeout=600)
    msgs = build_summary_messages(date, bars, env, actions, meta["metrics"], tf=tf)
    resp = llm.chat(msgs)
    if resp.get("finish_reason") == "length":
        print("警告：输出达到 max_tokens 上限，复盘可能仍被截断，请调大 --max-tokens", flush=True)

    with open(os.path.join(run_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write(resp["content"].strip() + "\n")

    meta["summary"] = {"latency_s": resp["latency_s"], "usage": resp.get("usage") or {}, "max_tokens": args.max_tokens}
    meta.pop("summary_error", None)
    with open(os.path.join(run_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print(f"summary.md 已更新（{len(resp['content'])} 字符，{resp['latency_s']}s，finish={resp['finish_reason']}）")


if __name__ == "__main__":
    main()
