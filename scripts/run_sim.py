# -*- coding: utf-8 -*-
"""单日模拟盘 runner：逐根 1 分钟 K 线推给 agent，收盘后由 agent 写复盘并退出。

用法：
    python scripts/run_sim.py --date 2023-12-01
    python scripts/run_sim.py --date 2023-12-01 --model qwen4-35b-a3b-gsq-rco-q3_k --capital 10000

产物（默认 runs/<date>_<model>/）：
    decisions.jsonl  每根 K 线的上下文、原始回复、解析后的决策、环境反馈、耗时与 token
    trades.csv       成交明细
    equity.csv       逐分钟权益
    summary.md       收盘后 agent 自写的复盘
    meta.json        参数、指标、用量汇总
"""
import argparse
import csv
import json
import math
import os
import statistics
import sys
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from sim.env import Dataset, PaperEnv, DATA_DIR  # noqa: E402
from sim.llm import DEFAULT_MODEL, LLMClient, resolve_endpoint  # noqa: E402
from sim.prompt import (  # noqa: E402
    build_bar_prompt,
    build_day_context,
    build_summary_messages,
    build_system_prompt,
    parse_decision,
)

TRADE_COLS = ["no", "side", "qty", "entry_time", "entry_price", "exit_time", "exit_price",
              "exit_reason", "stop_loss", "take_profit", "gross_pnl", "fees", "net_pnl"]


def compute_metrics(env, equity_rows, bars):
    start_eq = env.capital
    final_eq = env.cash if env.pos is None else env.equity(bars[-1]["close"])
    peak = start_eq
    max_dd = 0.0
    for r in equity_rows:
        peak = max(peak, r["equity"])
        if peak > 0:
            max_dd = max(max_dd, (peak - r["equity"]) / peak)
    pnls = [t["net_pnl"] for t in env.trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = abs(sum(losses) / len(losses)) if losses else None
    payoff = round(avg_win / avg_loss, 2) if (avg_win is not None and avg_loss) else None

    # 夏普率（年化）：逐 bar 权益收益率 r_t = eq_t/eq_{t-1} - 1，
    # Sharpe = mean(r)/std(r) * sqrt(252 * 每日 bar 数)，无风险利率取 0，std 为样本标准差。
    bars_per_day = len(equity_rows)
    seq = [start_eq] + [r["equity"] for r in equity_rows]
    rets = [seq[i] / seq[i - 1] - 1 for i in range(1, len(seq)) if seq[i - 1] > 0]
    sharpe = None
    if len(rets) > 1:
        sd = statistics.stdev(rets)
        if sd > 0:
            sharpe = round(statistics.mean(rets) / sd * math.sqrt(252 * bars_per_day), 2)

    bh = bars[-1]["close"] / bars[0]["open"] - 1
    return {
        "start_equity": round(start_eq, 2),
        "final_equity": round(final_eq, 2),
        "net_pnl": round(final_eq - start_eq, 2),
        "return_pct": round((final_eq / start_eq - 1) * 100, 3),
        "max_drawdown_pct": round(max_dd * 100, 3),
        "num_trades": len(pnls),
        "num_wins": len(wins),
        "num_losses": len(losses),
        "win_rate_pct": round(len(wins) / len(pnls) * 100, 1) if pnls else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else (None if not wins else "inf"),
        "avg_win": round(avg_win, 2) if avg_win is not None else None,
        "avg_loss": round(avg_loss, 2) if avg_loss is not None else None,
        "payoff_ratio": payoff,
        "sharpe_ratio": sharpe,
        "bars_per_day": bars_per_day,
        "total_fees": round(env.total_fees, 2),
        "buy_hold_pct": round(bh * 100, 3),
    }


def main():
    ap = argparse.ArgumentParser(description="单日 LLM 模拟盘")
    ap.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    ap.add_argument("--timeframe", type=int, default=3, help="K 线周期（分钟），默认 3")
    ap.add_argument("--model", default=None, help=f"模型（默认 {DEFAULT_MODEL}）")
    ap.add_argument("--capital", type=float, default=10000.0)
    ap.add_argument("--out", default=None, help="输出目录（默认 runs/<date>_<model>）")
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--recent", type=int, default=20, help="上下文里最近 1 分钟 K 线根数")
    ap.add_argument("--no-summary", action="store_true", help="跳过收盘复盘（调试用）")
    ap.add_argument("--experience-file", default=None, help="过往经验文本文件，注入系统提示词")
    args = ap.parse_args()

    date = args.date
    tf = args.timeframe
    ds = Dataset(tf=tf)
    bars = ds.day(date)
    n = len(bars)

    probe = LLMClient(model=args.model)  # 先解析出 provider/model
    model_id = probe.model
    provider = probe.provider
    out_dir = args.out or os.path.join(PROJECT_ROOT, "runs", f"{date}_{tf}m_{model_id}")
    os.makedirs(out_dir, exist_ok=True)

    llm = LLMClient(model=args.model, temperature=args.temperature, max_tokens=args.max_tokens, timeout=args.timeout)
    env = PaperEnv(bars, capital=args.capital)

    experience = None
    if args.experience_file and os.path.exists(args.experience_file):
        with open(args.experience_file, encoding="utf-8") as f:
            experience = f.read().strip() or None
    if experience:
        with open(os.path.join(out_dir, "experience_in.md"), "w", encoding="utf-8") as f:
            f.write(experience + "\n")

    day_ctx = build_day_context(ds, date, bars)
    system_prompt = build_system_prompt(day_ctx, tf=tf, n_bars=n, experience=experience)
    messages_base = [{"role": "system", "content": system_prompt}]

    print(f"=== 模拟盘 {date} | SPY {tf}m | {n} 根 K 线 | 初始 ${args.capital:,.0f} | 模型 {provider}/{model_id} ===", flush=True)
    print(f"输出目录: {out_dir}", flush=True)

    decisions_path = os.path.join(out_dir, "decisions.jsonl")
    f_dec = open(decisions_path, "w", encoding="utf-8")
    equity_rows = []
    actions = []        # 结构化决策记录（给复盘用）
    action_log = []     # 给下一根 K 线提示词用的简短字符串
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
    last_msg = None
    last_reject = None
    t_start = time.time()

    try:
        for i, bar in enumerate(bars):
            env.process_bar(i, bar)
            eq = env.equity(bar["close"])
            equity_rows.append({
                "datetime_et": bar["et"], "time": bar["time"], "close": bar["close"],
                "cash": round(env.cash, 2),
                "position_qty": 0 if env.pos is None else env.pos["side"] * env.pos["qty"],
                "equity": round(eq, 2),
                "realized_pnl": round(env.realized, 2),
            })

            if i == n - 1:
                # 最后一根：不再决策，直接收盘结算
                settle_events = env.settle_at_close(i, bar)
                if settle_events:
                    print(f"[{i + 1:03d}/{n}] {bar['time']} 收盘结算: " + "；".join(settle_events), flush=True)
                final_eq = env.cash
                equity_rows[-1].update({
                    "cash": round(env.cash, 2), "position_qty": 0,
                    "equity": round(final_eq, 2), "realized_pnl": round(env.realized, 2),
                })
                break

            # ---- 组织上下文并请求模型 ----
            user_prompt = build_bar_prompt(env, bars, i, action_log, last_msg=last_msg, recent_n=args.recent, tf=tf)
            messages = messages_base + [{"role": "user", "content": user_prompt}]
            t0 = time.time()
            resp = llm.chat(messages)
            raw = resp["content"]
            dec, perr = parse_decision(raw)

            retry_used = False
            if dec is None:
                retry_used = True
                corr = (f"你上一次的回复无法解析为合法 JSON（{perr}）。"
                        f"请只输出一个 JSON 对象，不要 markdown 代码块或任何其他文字。")
                resp2 = llm.chat(messages + [
                    {"role": "assistant", "content": raw or "(空)"},
                    {"role": "user", "content": corr},
                ])
                raw2 = resp2["content"]
                dec, perr = parse_decision(raw2)
                if resp2["usage"].get("prompt_tokens") is not None:
                    for k in ("prompt_tokens", "completion_tokens"):
                        resp["usage"][k] = resp["usage"].get(k, 0) + resp2["usage"].get(k, 0)
                resp["reasoning"] = (resp["reasoning"] + "\n---重试---\n" + resp2["reasoning"]).strip()
                resp["latency_s"] = round(resp["latency_s"] + resp2["latency_s"], 2)
                raw = raw2
                if dec is None:
                    dec = {"action": "hold", "reason": f"（输出无法解析：{perr}，自动 hold）"}

            # ---- 交给环境校验并挂单 ----
            ok, msg = env.apply_decision(dec, bar, i)
            if not ok:
                msg_full = "被拒绝: " + msg
            else:
                msg_full = msg
            reason = str(dec.get("reason", "") or "")
            last_msg = msg_full
            if dec.get("action") != "hold":
                params = " ".join(
                    f"{k}={dec[k]}" for k in ("qty", "limit_price", "stop_loss", "take_profit", "order_id")
                    if k in dec and dec[k] is not None
                )
                s = f"{bar['time']} {dec['action']}{'' if ok else '(被拒)'} {params}｜{'成功' if ok else '被拒: ' + msg}｜理由: {reason[:80]}"
                action_log.append(s)
                actions.append({
                    "idx": i, "time": bar["time"], "action": dec["action"], "ok": ok,
                    "msg": msg, "reason": reason, "decision": dec, "events": list(env.events),
                })

            usage = resp.get("usage") or {}
            pt = usage.get("prompt_tokens", 0) or 0
            ct = usage.get("completion_tokens", 0) or 0
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
            total_usage["prompt_tokens"] += pt
            total_usage["completion_tokens"] += ct
            total_usage["cached_tokens"] += cached

            rec = {
                "idx": i, "time_et": bar["time"], "datetime_et": bar["et"],
                "bar": {"open": bar["open"], "high": bar["high"], "low": bar["low"],
                        "close": bar["close"], "volume": bar["volume"]},
                "state": {
                    "cash": round(env.cash, 2), "equity": round(env.equity(bar["close"]), 2),
                    "position": None if env.pos is None else {
                        "side": env.pos["side"], "qty": env.pos["qty"],
                        "entry_price": env.pos["entry_price"], "entry_time": env.pos["entry_time"],
                        "stop_loss": env.pos["stop_loss"], "take_profit": env.pos["take_profit"],
                    },
                    "pending": None if env.pending is None else env.pending,
                },
                "decision": dec, "accepted": ok, "env_msg": msg,
                "reasoning": resp["reasoning"], "raw_content": raw,
                "parse_error": perr, "retry_used": retry_used,
                "usage": usage, "latency_s": resp["latency_s"], "prompt_user": user_prompt,
            }
            f_dec.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f_dec.flush()

            print(
                f"[{i + 1:03d}/{n}] {bar['time']} c={bar['close']:.2f} eq=${eq:,.2f} | "
                f"{dec['action']}{'' if ok else ' (REJECT)'}"
                f"{' qty=' + str(dec.get('qty')) if dec.get('qty') is not None else ''} | {resp['latency_s']:.1f}s"
                f"{' | ' + '；'.join(env.events) if env.events else ''}"
                f"{'' if ok else ' | ' + msg[:70]}",
                flush=True,
            )
    finally:
        f_dec.close()

    elapsed = time.time() - t_start

    # ---- 写 equity / trades ----
    with open(os.path.join(out_dir, "equity.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["datetime_et", "time", "close", "cash", "position_qty", "equity", "realized_pnl"])
        w.writeheader()
        w.writerows(equity_rows)
    with open(os.path.join(out_dir, "trades.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_COLS)
        w.writeheader()
        w.writerows(env.trades)

    metrics = compute_metrics(env, equity_rows, bars)
    print("\n=== 收盘 ===", flush=True)
    for k, v in metrics.items():
        print(f"  {k}: {v}", flush=True)
    print(f"  耗时: {elapsed:.0f}s | tokens: prompt {total_usage['prompt_tokens']:,} "
          f"(cached {total_usage['cached_tokens']:,}), completion {total_usage['completion_tokens']:,}", flush=True)

    meta = {
        "date": date, "symbol": "SPY.US", "provider": provider, "model": model_id,
        "params": {
            "timeframe": tf, "capital": args.capital, "slippage": env.slippage,
            "commission_per_share": env.commission_per_share, "commission_min": env.commission_min,
            "max_leverage": env.max_leverage, "temperature": args.temperature,
            "max_tokens": args.max_tokens, "recent_bars": args.recent,
        },
        "metrics": metrics, "usage": total_usage,
        "bars": n, "decisions": len(actions), "elapsed_s": round(elapsed, 1),
        "experience_used": bool(experience),
    }

    # ---- 收盘复盘 ----
    if not args.no_summary:
        print("\n生成收盘复盘 ...", flush=True)
        msgs = build_summary_messages(date, bars, env, actions, metrics, tf=tf)
        try:
            sresp = llm.chat(msgs, max_tokens=16384)
            with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8") as f:
                f.write(sresp["content"].strip() + "\n")
            su = sresp.get("usage") or {}
            meta["summary"] = {"latency_s": sresp["latency_s"], "usage": su}
            total_usage["prompt_tokens"] += su.get("prompt_tokens", 0) or 0
            total_usage["completion_tokens"] += su.get("completion_tokens", 0) or 0
            print(f"复盘已保存: {os.path.join(out_dir, 'summary.md')} ({sresp['latency_s']:.1f}s)", flush=True)
        except Exception as ex:
            print(f"复盘生成失败: {ex}", flush=True)
            meta["summary_error"] = str(ex)

    meta["elapsed_s"] = round(time.time() - t_start, 1)
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print(f"全部完成，用时 {meta['elapsed_s']:.0f}s，产物在 {out_dir}", flush=True)


if __name__ == "__main__":
    main()
