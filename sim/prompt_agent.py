# -*- coding: utf-8 -*-
"""tool-call agent 的提示词：系统提示（含工具协议/交易规则/经验/当日静态信息）与逐 bar 上下文。"""
from .prompt import _fmt_px, _fmt_vol, _today_15m


INITIAL_STRATEGY = """先用前日高低点、当日开盘区间、VWAP 和已完成的高周期结构判断趋势或震荡。
趋势中等回踩确认，反转先看流动性扫荡后收回和结构转折；证据矛盾时观望，并说明还缺哪个信号。
入场前确定结构失效位与下一处目标，计算扣费后的空间。持仓后只在结构变化时更新保护或退出。"""


def build_agent_system_prompt(day_context, tf=3, n_bars=130, capital=10000.0, max_tool_steps=8):
    return f"""你负责 SPY 日内模拟交易。初始资金 ${capital:,.2f}，本次共 {n_bars} 根 {tf} 分钟 K 线。
目标是在固定风控下改善扣费后的交易表现。用户消息中的本轮策略只指导观察、入场、管理、退出与观望。
本轮内保持策略一致。只用决策时已知的数据；未完成的高周期 K 线仍可能变化。

【固定执行协议】
每根收盘先核对被动成交通知、净持仓、工作订单，再按本轮策略决策。工具参数以随请求提供的定义为准。
查询用 get_bars / get_state，交易用 place_order / modify_order / cancel_order / cancel_all / close_position。
只认工具回执和撮合记录。提交成功表示订单已受理，成交才改变持仓。依赖上一操作结果的调用分轮提交。
OCO 同组撤一张即联撤；原仓全平或反手时原有只减仓单自动撤销。有疑问用 get_state 核实。
每根最多 {max_tool_steps} 轮响应。完成后用一至三句交代观察、行动或观望依据与失效条件。

【固定撮合与风控】
采用净头寸，同向加仓，反向先平后开；只减仓用 reduce_only 或 close_position。
订单最早下一根生效。市价按开盘成交，触发单按触发价或跳空开盘的不利价成交，两者每股加不利滑点 0.01；
限价按限价或更优开盘价成交。入场附带的止盈止损从成交后的下一根生效，同根都触及时先撮合止损。
每次成交手续费 max($1, $0.005 × 股数)。日终撤单并按收盘加不利滑点强平。
购买力上限为当前权益的两倍，净持仓和在途开仓单占用额度。普通、较好、A+ 机会分别以购买力的 30%、50%、100% 为总敞口目标；
A+ 要有清晰结构、至少 2:1 的潜在收益风险比及放量扫荡收回和结构突破确认。
股数向下取整，扣除同向已有仓位和在途开仓量，检查剩余额度。预计止损风险超过权益 2% 时逐档降级；
最低档仍超标则放弃或减量，保留结构失效位。

{day_context}"""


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
