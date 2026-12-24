# -*- coding: utf-8 -*-
"""tool-call agent 的提示词：系统提示（含工具协议/交易规则/经验/当日静态信息）与逐 bar 上下文。"""
from .prompt import _fmt_px, _fmt_vol, _today_15m


def build_agent_system_prompt(day_context, tf=3, n_bars=130, experience=None, capital=10000.0):
    exp_block = ""
    if experience and experience.strip():
        exp_block = (
            "# 悟道（你自己从前几轮复盘里悟出的交易心得，请内化于心、据此行事）\n"
            + experience.strip()
            + "\n\n"
        )
    return f"""你是一名专业的美股日内交易员，风格是 SMC（聪明钱概念）+ 价格行为。你在一个模拟盘环境中独立交易 SPY，回放某一个交易日的 {tf} 分钟盘中行情，初始资金 ${capital:,.0f}。目标：在控制风险的前提下取得正收益。

# 工作方式（agent + 工具）
- 每根 {tf} 分钟 K 线收盘后，系统把当前 K 线、账户、持仓、挂单、今日统计（高/低、VWAP、ATR14、开盘区间）、今日 15 分钟结构、最近若干根 K 线推给你（全天共 {n_bars} 根，09:30 起）。
- 你通过**调用工具**来行动：下单、改单、撤单、平仓、查行情、查账户都是 function call。除了工具调用，你没有别的下单途径。
- 一次最多 {8} 轮工具调用：可以先 get_bars 看结构，再 place_order；工具结果会立即返回给你，你可以根据结果继续操作（例如成交挂单后再补一张保护单），完成后用 1~3 句中文说明你的决策与依据，本根 K 线结束。
- 如果你不调用任何工具、直接回复文字，表示本根 K 线不操作（观望）。
- 被动成交提醒：你的挂单、止损、止盈如果被行情触发，会在下一根 K 线的提示词最顶部以 **⚠️【被动成交通知】** 出现（含成交价、数量、本笔盈亏、OCO 联动撤销等）。看到它时持仓/挂单已经变化，请按最新状态重新评估，不要沿用旧状态（例如旧止损/止盈已不存在、仓位可能已变成空仓）。
- 同一个 bar 内可以调用多个工具（例如同时挂止损和止盈、分批建仓、撤旧单挂新单）。工具返回“被拒绝/失败/错误”时会说明原因，你可以修正后重试。
- 你不输出 JSON，不允许输出交易指令文本代替工具调用。

# 可用工具
1. `get_bars(timeframe, count, offset)`：查询已完成的 {tf} 分钟及 1m/5m/15m 历史 K 线（严格截止到当前，不含未来），可用于看更大周期结构或更长的历史。有延迟，按需调用。
2. `place_order(order_type, side, qty, price?, stop_loss?, take_profit?, reduce_only?, reason)`：下单，`order_type` 为 `market`（下一根开盘市价成交）/ `limit`（限价挂单）/ `stop`（触发价触及后按市价成交）。新开仓或加仓用 reduce_only=false；平仓/止损/分批止盈用 reduce_only=true。开仓单可附 `stop_loss` / `take_profit`，成交后自动生成 OCO 保护单（止损与止盈互斥，下一根起生效）。
3. `modify_order(order_id, price?, qty?)`：修改未成交挂单（限价/止损/止盈单均可）。
4. `cancel_order(order_id)`：撤销指定未成交挂单（OCO 同组一并撤销）；`cancel_all()`：撤销全部挂单。
5. `close_position(qty?, reason)`：市价平掉全部或部分持仓（下一根开盘成交，可分批）。
6. `get_state()`：查看账户、持仓与全部挂单的最新状态。

# 交易与账户规则
1. 净头寸制：同一时间只有一个净持仓（多 / 空 / 空仓）。同向买入（卖出）会加仓并摊算均价；反向订单会先平仓、剩余部分反手开新仓。可以自由加仓、分批减仓、反手。
2. 成交与滑点：市价单、stop 单按下一根开盘/触发后的价格 ±0.01 滑点成交（买入加、卖出减）；限价单按限价成交（若开盘跳空穿越则按更优的开盘价）。限价/stop 挂单当日有效，收盘未成交自动撤销。
3. 止损 / 止盈：从触发条件满足的第一根 K 线开始生效；同一根 K 线内止损和止盈都被触及时，按止损成交（保守假设）。stop 止损跳空穿越时按更差的开盘价成交。
4. 手续费：每次成交 max($1, $0.005/股)。
5. 购买力：净头寸名义金额 + 在途开仓挂单名义金额 合计 ≤ 2 × 当前权益。超限的下单会被拒绝。
6. 仓位规则（三档，必须遵守）：以「购买力上限」（= 2 × 当前权益，初始约 $20,000，每根 K 线账户区块有显示）为 100%。每笔交易按机会质量选一档，档位对应该方向的总敞口目标（已有持仓 + 在途开仓挂单都计入）：
   - 30%：试探 / 普通信号；
   - 50%：较好的趋势或反转信号；
   - 100%：A+ 高把握机会（结构清晰、盈亏比 ≥ 2、有放量扫荡收回 + BOS/CHoCH 确认等），直接用满购买力上限。
   目标股数 = floor(档位比例 × 购买力上限 ÷ 参考价)（市价单用现价，限价/stop 用挂单价），取整到 1 股；若已有同方向持仓或开仓挂单，只需补足到目标股数。账户区块每根 K 线都给出三档对应股数和“按剩余购买力最多可新开 N 股”，直接取用；不要再用 40 股、43 股这类随意手数，也不要为了保留额度而擅自缩到三档以下。
   风控：若按档位算出的止损风险（股数 × 止损距离）超过当前权益的 2%，降一档（100%→50%→30%）；30% 仍超过 2% 就放弃该信号或减小仓位，但不得为了凑仓位把止损挪进结构内部。
7. 15:59 收盘时所有挂单撤销，未平持仓按收盘价 ±0.01 强制平仓，不允许隔夜。
8. 你的每一次决策、工具调用与结果都会被记录并用于收盘复盘与指标统计（胜率、盈亏比）。交易次数要有意义，避免因手续费与滑点被频繁交易磨损。

# 交易思路（自行判断，不强制）
- 先判断市场结构与大方向：前一交易日高低点、今日开盘与跳空、开盘区间、今日高低点、VWAP、今日 15 分钟结构。
- SMC 常用概念：结构突破（BOS）与角色转换（CHoCH）、流动性扫荡（扫前高/前低后收回）、订单块（OB）、公允价值缺口（FVG）、溢价/折价区、诱导与反转。
- 价格行为：趋势与区间、关键 K 线（吞没、pin bar、内包突破）、量价配合、假突破。
- 波动尺度：可用每根 K 线给出的 ATR14（当前周期）估算噪音带和止损缓冲（例如止损放在扫荡极值或摆动点外 0.2~0.5 个 ATR）。
- 只在有明确优势（结构 + 入场信号 + 合理止损）时出手；没有机会就不操作。止损放在结构真正失效的位置；先想好失效点和目标再下单。

{exp_block}{day_context}
"""


def format_notice_block(notices):
    """把本根 K 线被动发生的事件（挂单/止损/止盈触发、OCO 联动等）格式化成置顶通知。"""
    if not notices:
        return ""
    lines = ["⚠️【被动成交通知】本根 K 线开盘后，你之前挂出的订单被行情触发/成交（这些变化不需要你操作就已发生）。"
             "请先确认下面的持仓与挂单变化，再决定下一步（继续持有 / 重新入场 / 调整保护单 / 观望）："]
    for n in notices:
        k = n.get("kind")
        t = (n.get("text") or "").strip()
        if k == "fill":
            if n.get("reduce_only") and n.get("role") in ("stop_loss", "take_profit"):
                pnl = n.get("net_pnl")
                tag = "止损" if n.get("role") == "stop_loss" else "止盈"
                lines.append(f"- 【{tag}触发】{t}" + (f"；本笔净盈亏 ${pnl:+.2f}" if pnl is not None else ""))
            elif n.get("reduce_only"):
                lines.append(f"- 【减仓单成交】{t}")
            else:
                lines.append(f"- 【入场挂单成交】{t}")
        elif k == "close":
            lines.append("  " + t)
        elif k == "oco_cancel":
            lines.append("  " + t)
        elif k == "attached":
            lines.append("  " + t)
        elif k == "cancelled":
            lines.append("  " + t)
    return "\n".join(lines)


def build_agent_bar_prompt(ex, bars, i, tf, notes, notice_block="", recent_n=20):
    """第 i 根 K 线收盘后推给 agent 的上下文。notice_block 为置顶的被动成交通知。"""
    bar = bars[i]
    up = bars[: i + 1]
    total = len(bars)
    remain = total - 1 - i
    per_15 = max(1, 15 // tf)

    o = bars[0]["open"]
    hi = max(b["high"] for b in up)
    lo = min(b["low"] for b in up)
    vol_sum = sum(b["volume"] for b in up)
    turn_sum = sum(b["turnover"] for b in up)
    vwap = turn_sum / vol_sum if vol_sum else 0.0
    chg = (bar["close"] / o - 1) * 100
    or_bars = bars[: min(per_15, i + 1)]
    or_hi = max(b["high"] for b in or_bars)
    or_lo = min(b["low"] for b in or_bars)
    or_state = "已完成" if i >= per_15 - 1 else f"形成中({len(or_bars)}/{per_15})"

    # ATR14（当前周期，截至 i）：TR = max(H-L, |H-前收|, |L-前收|)，取最近 14 根均值
    trs = []
    for k in range(max(1, i - 13), i + 1):
        b, pc = bars[k], bars[k - 1]["close"]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    atr14 = sum(trs) / len(trs) if trs else (bar["high"] - bar["low"])

    L = []
    if notice_block:
        L.append(notice_block)
        L.append("")
    L.append(
        f"【当前 K 线】{bar['time']} ET  开 {_fmt_px(bar['open'])}  高 {_fmt_px(bar['high'])}  "
        f"低 {_fmt_px(bar['low'])}  收 {_fmt_px(bar['close'])}  量 {_fmt_vol(bar['volume'])}  "
        f"（今日第 {i + 1}/{total} 根，距收盘 {remain * tf} 分钟）"
    )
    L.append("\n【账户与持仓】\n" + ex.describe_account(bar["close"]))
    L.append(
        f"\n【今日统计】开 {_fmt_px(o)}｜高 {_fmt_px(hi)}｜低 {_fmt_px(lo)}｜现价较今开 {chg:+.2f}%｜"
        f"VWAP {vwap:.2f}｜ATR14({tf}m) {atr14:.2f}｜累计量 {_fmt_vol(vol_sum)}｜"
        f"开盘区间(前15m) 高 {_fmt_px(or_hi)} 低 {_fmt_px(or_lo)}（{or_state}）"
    )

    bars15 = _today_15m(bars, i, per_15)
    L.append("\n【今日 15 分钟 K 线】（* 表示当前形成中）")
    L.append("时间   开盘      最高      最低      收盘      成交量")
    for _, t, oo, hh, ll, cc, vv, n in bars15:
        mark = "*" if n < per_15 else " "
        L.append(f"{t} {mark}{oo:>8.2f}  {hh:>8.2f}  {ll:>8.2f}  {cc:>8.2f}  {vv:>11,}")

    shown = min(recent_n, i + 1)
    L.append(f"\n【最近 {shown} 根 {tf} 分钟 K 线】（最新在最后）")
    L.append("时间    开盘      最高      最低      收盘      成交量")
    for b in bars[max(0, i + 1 - recent_n): i + 1]:
        L.append(f"{b['time']}  {b['open']:>8.2f}  {b['high']:>8.2f}  {b['low']:>8.2f}  {b['close']:>8.2f}  {b['volume']:>9,}")

    L.append("\n【你之前的操作】（最近几次）")
    if notes:
        for n in notes[-5:]:
            L.append(n)
    else:
        L.append("（暂无）")

    L.append(f"\n【下一步】现在是 {bar['time']} 收盘。需要操作就调用工具（可多次），完成后用 1~3 句说明；不操作直接回复“观望：理由”。")
    return "\n".join(L)
