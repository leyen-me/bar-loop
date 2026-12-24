# -*- coding: utf-8 -*-
"""模拟盘绩效指标（v1 run_sim 与 v2 run_agent 共用）。

env 需要提供：capital, pos, cash, equity(price), trades([{net_pnl}]), total_fees。
"""
import math
import statistics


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
