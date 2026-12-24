# -*- coding: utf-8 -*-
"""v2 单日模拟盘：真正的 tool-call agent（function calling），自主控制仓位与订单。

每个 bar 收盘后，agent 在一个多轮工具循环里自由决策（查行情、下单、改单、撤单、加减仓、反手、分批平仓），
直到它停止调用工具并给出说明；最后在所有工具结果的基础上收盘、强平、统计指标并写复盘。

用法：
    python scripts/run_agent.py --date 2023-12-01
    python scripts/run_agent.py --date 2023-12-01 --experience-file runs/..._loop/experience.md
产物（默认 runs/<date>_<tf>m_<model>_agent/）：decisions.jsonl / trades.csv / equity.csv / summary.md / meta.json
"""
import argparse
import csv
import json
import os
import sys
import time
from types import SimpleNamespace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from sim.config import setup_utf8_stdio  # noqa: E402
from sim.env import DATA_DIR, Dataset  # noqa: E402
from sim.exchange import Exchange  # noqa: E402
from sim.llm import DEFAULT_MODEL, LLMClient  # noqa: E402
from sim.metrics import compute_metrics  # noqa: E402
from sim.prompt import build_day_context, build_summary_messages  # noqa: E402
from sim.prompt_agent import INITIAL_STRATEGY, build_agent_bar_prompt, build_agent_system_prompt, format_notice_block  # noqa: E402
from sim.tools import TOOL_SCHEMAS, BarProvider, ToolBox  # noqa: E402

TRADE_COLS = ["no", "side", "qty", "entry_time", "entry_price", "exit_time", "exit_price",
              "exit_reason", "stop_loss", "take_profit", "init_stop_loss", "init_take_profit",
              "gross_pnl", "fees", "net_pnl"]
MUTATING = ("place_order", "modify_order", "cancel_order", "cancel_all", "close_position")


def _log_args(arguments):
    """工具执行层已返回参数错误；日志仍需记录这一步。"""
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _summarize_tools(tool_log, final_text):
    """把一根 bar 内的工具调用映射成看板/复盘用的 decision 结构（兼容 v1 字段）。"""
    mut = [t for t in tool_log if t["name"] in ("place_order", "modify_order", "cancel_order", "cancel_all", "close_position")]
    if not mut:
        return {"action": "hold", "reason": (final_text or "观望").strip()[:300]}, True, "hold"

    def _ok(t):
        return not (t["result"] or "").startswith(("被拒绝", "失败", "错误"))

    # 主决策优先取“成功”的那次调用；全部失败时才取第一次（卡片显示被拒）
    good = [t for t in mut if _ok(t)]
    first = good[0] if good else mut[0]
    a = _log_args(first["arguments"])
    name = first["name"]
    dec = {"reason": str(a.get("reason") or final_text or "")[:300]}
    if name == "place_order":
        ot = str(a.get("order_type", "")).lower()
        side = str(a.get("side", "")).lower()
        dec["action"] = {"market": side, "limit": f"{side}_limit", "stop": f"{side}_stop"}.get(ot, "place")
        for k in ("qty", "price", "stop_loss", "take_profit"):
            if a.get(k) is not None:
                dec[k if k != "price" else "limit_price"] = a[k]
    elif name == "modify_order":
        dec["action"] = "modify"
        dec["order_id"] = a.get("order_id")
        if a.get("price") is not None:
            dec["limit_price"] = a.get("price")
        if a.get("qty") is not None:
            dec["qty"] = a.get("qty")
    elif name == "cancel_order":
        dec["action"] = "cancel"
        dec["order_id"] = a.get("order_id")
    elif name == "cancel_all":
        dec["action"] = "cancel"
        dec["order_id"] = "all"
    elif name == "close_position":
        dec["action"] = "close"
        if a.get("qty") is not None:
            dec["qty"] = a.get("qty")
    ok = _ok(first)
    parts = []
    for t in mut:
        prefix = "" if _ok(t) else "✗ "
        parts.append(prefix + (t["result"] or "").replace("\n", " ")[:200])
    msg = "；".join(parts)
    if len(mut) > 1:
        n_bad = sum(1 for t in mut if not _ok(t))
        dec["extra_calls"] = f"{len(mut) - 1} 次其他操作" + (f"（其中 {n_bad} 次被拒）" if n_bad else "")
    return dec, ok, msg


def trim_history(messages, budget):
    """Drop whole past bar turns, keeping system and the active tool chain together."""
    sizes = [len(json.dumps(m, ensure_ascii=False).encode("utf-8")) + 16 for m in messages]
    size = sum(sizes)
    starts = [i for i, m in enumerate(messages) if m["role"] == "user"]
    cut = 1
    for next_turn in starts[1:]:
        if size <= budget:
            break
        size -= sum(sizes[cut:next_turn])
        cut = next_turn
    del messages[1:cut]
    return sum(i < cut for i in starts)


def main():
    setup_utf8_stdio()
    ap = argparse.ArgumentParser(description="单日 tool-call agent 模拟盘")
    ap.add_argument("--date", required=True)
    ap.add_argument("--timeframe", type=int, default=3)
    ap.add_argument("--model", default=None, help=f"模型（默认 {DEFAULT_MODEL}）")
    ap.add_argument("--capital", type=float, default=10000.0)
    ap.add_argument("--out", default=None, help="输出目录（默认 runs/<date>_<tf>m_<model>_agent）")
    ap.add_argument("--max-tool-steps", type=int, default=8, help="每根 K 线最多几轮工具调用")
    ap.add_argument("--recent", type=int, default=20, help="上下文里最近 K 线根数")
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--max-bars", type=int, default=0, help="调试用：只跑前 N 根（0=全天）")
    ap.add_argument("--experience-file", default=None)
    ap.add_argument("--no-summary", action="store_true")
    args = ap.parse_args()

    date, tf = args.date, args.timeframe
    ds = Dataset(tf=tf)
    bars_all = ds.day(date)
    n = len(bars_all) if not args.max_bars else min(len(bars_all), args.max_bars)
    bars = bars_all[:n]

    probe = LLMClient(model=args.model)
    model_id, provider = probe.model, probe.provider
    out_dir = args.out or os.path.join(PROJECT_ROOT, "runs", f"{date}_{tf}m_{model_id}_agent")
    os.makedirs(out_dir, exist_ok=True)
    llm = LLMClient(model=args.model, temperature=args.temperature, max_tokens=args.max_tokens, timeout=args.timeout)

    experience = None
    if args.experience_file and os.path.exists(args.experience_file):
        with open(args.experience_file, encoding="utf-8") as f:
            experience = f.read().strip() or None
    with open(os.path.join(out_dir, "experience_in.md"), "w", encoding="utf-8") as f:
        f.write((experience or INITIAL_STRATEGY) + "\n")

    ex = Exchange(bars, capital=args.capital)
    toolbox = ToolBox(ex, BarProvider(), tf_minutes=tf)
    day_ctx = build_day_context(ds, date, bars)
    system_prompt = build_agent_system_prompt(day_ctx, tf=tf, n_bars=len(bars), capital=args.capital, max_tool_steps=args.max_tool_steps)

    print(f"=== [tool-call agent] {date} | SPY {tf}m | {n} 根 K 线 | 初始 ${args.capital:,.0f} | "
          f"{provider}/{model_id} | 经验注入: {'是' if experience else '否'} ===", flush=True)
    print(f"输出目录: {out_dir}", flush=True)

    trades_path = os.path.join(out_dir, "trades.csv")

    def write_trades():
        """实时写 trades.csv（先写 .tmp 再原子替换），看板据此在运行中就能画出准确的开/平仓标记。"""
        tmp = trades_path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=TRADE_COLS)
            w.writeheader()
            for t in ex.trades:
                w.writerow({k: ("" if t.get(k) is None else t.get(k)) for k in TRADE_COLS})
        os.replace(tmp, trades_path)

    n_trades_written = 0
    f_dec = open(os.path.join(out_dir, "decisions.jsonl"), "w", encoding="utf-8")
    equity_rows, actions, notes = [], [], []
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
    max_context = 0  # 全天单次请求的最大上下文占用（tokens）
    t_start = time.time()

    def snapshot_state(state_idx, bar):
        sl = tp = None
        for o in ex.working_orders(reduce_only=True):
            if o["role"] == "stop_loss" and o["type"] == "stop":
                sl = o["price"]
            elif o["role"] == "take_profit" and o["type"] == "limit":
                tp = o["price"]
        pos = None
        if ex.pos is not None:
            pos = {"side": ex.pos["side"], "qty": ex.pos["qty"], "entry_price": ex.pos["avg_price"],
                   "entry_time": ex.pos["opened_time"], "stop_loss": sl, "take_profit": tp}
        ws = ex.working_orders()
        pending = None
        if ws:
            o = ws[0]
            pending = {"id": o["id"], "type": o["type"], "side": o["side"], "qty": o["qty"],
                       "limit_price": o["price"], "reduce_only": o["reduce_only"], "role": o["role"]}
        orders = [{"id": o["id"], "type": o["type"], "side": o["side"], "qty": o["qty"], "price": o["price"],
                   "reduce_only": o["reduce_only"], "role": o["role"], "status": o["status"]} for o in ws]
        return {"cash": round(ex.cash, 2), "equity": round(ex.equity(bar["close"]), 2),
                "position": pos, "pending": pending, "orders": orders}

    messages = [{"role": "system", "content": system_prompt}]
    # UTF-8 byte size is a conservative proxy when the remote tokenizer is unavailable.
    schema_bytes = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False).encode("utf-8"))
    history_budget = llm.context_limit - args.max_tokens - schema_bytes - 256
    chat_file = open(os.path.join(out_dir, "chat.jsonl"), "w", encoding="utf-8")

    def log_message(message, idx=None, clock=None, **display):
        chat_file.write(json.dumps({"idx": idx, "time": clock, **message, **display}, ensure_ascii=False) + "\n")
        chat_file.flush()

    try:
        log_message(messages[0])
        for i, bar in enumerate(bars):
            events = ex.process_bar(i, bar)
            eq = ex.equity(bar["close"])
            equity_rows.append({"datetime_et": bar["et"], "time": bar["time"], "close": bar["close"],
                                "cash": round(ex.cash, 2), "position_qty": ex.signed_qty(),
                                "equity": round(eq, 2), "realized_pnl": round(ex.realized, 2)})
            if len(ex.trades) != n_trades_written:
                n_trades_written = len(ex.trades)
                write_trades()

            if i == n - 1:
                for e in events:
                    print(f"[{i + 1:03d}/{n}] {bar['time']} 事件: {e}", flush=True)
                settle_ev = ex.settle_at_close(i, bar)
                for e in settle_ev:
                    print(f"[{i + 1:03d}/{n}] {bar['time']} 收盘: {e}", flush=True)
                equity_rows[-1].update({"cash": round(ex.cash, 2), "position_qty": 0,
                                        "equity": round(ex.cash, 2), "realized_pnl": round(ex.realized, 2)})
                log_message({"role": "event", "content": "\n".join([*events, *settle_ev]) or "收盘结算完成"}, i, bar["time"])
                break

            notices = list(ex.notices)  # 被动成交/挂单触发等结构化事件（在 agent 操作之前发生）
            notice_block = format_notice_block(notices)
            user_prompt = build_agent_bar_prompt(ex, bars, i, tf, notes, notice_block=notice_block, recent_n=args.recent)
            user_prompt = f"【本轮策略】\n{experience or INITIAL_STRATEGY}\n\n{user_prompt}"
            market_message = {"role": "user", "content": user_prompt}
            messages.append(market_message)
            log_message(market_message, i, bar["time"], notices=notices)
            tool_log, reasoning_parts, final_text = [], [], ""
            bar_lat = 0.0
            bar_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
            steps_used = 0
            ctx_tokens = 0  # 本 bar 最后一次请求的上下文大小（messages 全量 tokens，即真实“上下文占用”）
            for step in range(args.max_tool_steps):
                removed = trim_history(messages, history_budget)
                if removed:
                    log_message({"role": "event", "content": f"上下文已移出最早的 {removed} 个行情轮次"}, i, bar["time"])
                resp = llm.chat(messages, tools=TOOL_SCHEMAS, tool_choice="auto")
                steps_used += 1
                bar_lat += resp["latency_s"]
                if resp.get("reasoning"):
                    reasoning_parts.append(resp["reasoning"])
                u = resp.get("usage") or {}
                ctx_tokens = u.get("prompt_tokens", 0) or 0
                max_context = max(max_context, ctx_tokens)
                bar_usage["prompt_tokens"] += u.get("prompt_tokens", 0) or 0
                bar_usage["completion_tokens"] += u.get("completion_tokens", 0) or 0
                bar_usage["cached_tokens"] += (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
                tcs = resp.get("tool_calls") or []
                assistant = {"role": "assistant", "content": resp.get("content") or ""}
                if tcs:
                    assistant["tool_calls"] = [{"id": t["id"], "type": "function",
                                                "function": {"name": t["name"], "arguments": t["arguments"]}} for t in tcs]
                messages.append(assistant)
                log_message(assistant, i, bar["time"], reasoning=resp.get("reasoning") or "")
                if not tcs:
                    final_text = resp.get("content") or ""
                    break
                for tc in tcs:
                    result = toolbox.execute(tc["name"], tc["arguments"], i, bar)
                    reply = {"role": "tool", "tool_call_id": tc["id"], "content": result}
                    messages.append(reply)
                    log_message(reply, i, bar["time"], name=tc["name"])
                    tool_log.append({"step": step, "name": tc["name"], "arguments": tc["arguments"], "result": result})
            else:
                final_text = "达到最大工具步数上限，本根结束"
                log_message({"role": "event", "content": final_text}, i, bar["time"])

            for k in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                total_usage[k] += bar_usage[k]

            dec, ok, msg = _summarize_tools(tool_log, final_text)
            state = snapshot_state(i, bar)
            if dec["action"] != "hold":
                params = " ".join(f"{k}={dec[k]}" for k in ("qty", "limit_price", "stop_loss", "take_profit", "order_id")
                                  if dec.get(k) is not None)
                notes.append(f"{bar['time']} {dec['action']} {params}".strip() + f"｜{msg[:90]}｜理由: {dec.get('reason', '')[:80]}")
            actions.append({"idx": i, "time": bar["time"], "action": dec["action"], "ok": ok, "msg": msg,
                                "reason": dec.get("reason", ""), "decision": dec})

            rec = {
                "idx": i, "time_et": bar["time"], "datetime_et": bar["et"],
                "bar": {"open": bar["open"], "high": bar["high"], "low": bar["low"], "close": bar["close"], "volume": bar["volume"]},
                "state": state, "decision": dec, "accepted": ok, "env_msg": msg,
                "reasoning": "\n---\n".join(reasoning_parts), "raw_content": final_text,
                "notices": notices, "events": list(events), "tool_steps": steps_used, "tools": tool_log,
                "usage": bar_usage, "latency_s": round(bar_lat, 2), "prompt_user": user_prompt,
                "context_tokens": ctx_tokens, "context_limit": llm.context_limit,
            }
            f_dec.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f_dec.flush()

            shown = []
            for t in tool_log:
                if t["name"] in MUTATING:
                    a = _log_args(t["arguments"])
                    tag = a.get("order_type") or a.get("order_id") or ""
                    shown.append(f"{t['name']}({a.get('side', '')}{' ' + str(tag) if tag else ''} {a.get('qty', '') or ''})"
                                 .replace("  ", " ").strip())
            summary_line = ("；".join(shown) if shown else "hold") + ("" if ok else " (REJECT)")
            print(f"[{i + 1:03d}/{n}] {bar['time']} c={bar['close']:.2f} eq=${eq:,.2f} | {summary_line} | "
                  f"steps={steps_used} {bar_lat:.1f}s" + (f" | {'；'.join(events)}" if events else ""), flush=True)
    finally:
        chat_file.close()
        f_dec.close()

    elapsed = time.time() - t_start
    with open(os.path.join(out_dir, "equity.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["datetime_et", "time", "close", "cash", "position_qty", "equity", "realized_pnl"])
        w.writeheader()
        w.writerows(equity_rows)
    write_trades()

    metrics = compute_metrics(ex, equity_rows, bars)
    print("\n=== 收盘 ===", flush=True)
    for k, v in metrics.items():
        print(f"  {k}: {v}", flush=True)
    print(f"  耗时: {elapsed:.0f}s | prompt {total_usage['prompt_tokens']:,}, completion {total_usage['completion_tokens']:,}", flush=True)

    meta = {
        "date": date, "symbol": "SPY.US", "provider": provider, "model": model_id, "agent": "tool_call",
        "params": {"timeframe": tf, "capital": args.capital, "slippage": ex.slippage,
                   "commission_per_share": ex.commission_per_share, "commission_min": ex.commission_min,
                   "max_leverage": ex.max_leverage, "temperature": args.temperature, "max_tokens": args.max_tokens,
                   "recent_bars": args.recent, "max_tool_steps": args.max_tool_steps},
        "metrics": metrics, "usage": total_usage, "bars": n, "decisions": sum(a["action"] != "hold" for a in actions),
        "elapsed_s": round(elapsed, 1), "experience_used": bool(experience),
        "context_limit": llm.context_limit,
        "context": {"limit": llm.context_limit, "max_tokens": max_context,
                    "remaining_at_max": llm.context_limit - max_context},
    }

    if not args.no_summary:
        print("\n生成收盘复盘 ...", flush=True)
        env_like = SimpleNamespace(capital=args.capital, total_fees=ex.total_fees, trades=ex.trades)
        msgs = build_summary_messages(date, bars, env_like, actions, metrics, tf=tf, strategy=experience or INITIAL_STRATEGY)
        try:
            sresp = llm.chat(msgs, max_tokens=16384)
            with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8") as f:
                f.write(sresp["content"].strip() + "\n")
            su = sresp.get("usage") or {}
            meta["summary"] = {"latency_s": sresp["latency_s"], "usage": su, "max_tokens": 16384}
            total_usage["prompt_tokens"] += su.get("prompt_tokens", 0) or 0
            total_usage["completion_tokens"] += su.get("completion_tokens", 0) or 0
            print(f"复盘已保存 ({sresp['latency_s']:.1f}s, finish={sresp['finish_reason']})", flush=True)
        except Exception as ex2:
            print(f"复盘生成失败: {ex2}", flush=True)
            meta["summary_error"] = str(ex2)

    meta["elapsed_s"] = round(time.time() - t_start, 1)
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print(f"全部完成，用时 {meta['elapsed_s']:.0f}s，产物在 {out_dir}", flush=True)


if __name__ == "__main__":
    main()
