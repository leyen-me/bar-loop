# -*- coding: utf-8 -*-
"""tool-call agent 的提示词：系统提示（策略/工具协议/交易规则/当日静态信息）与逐 bar 行情消息。"""
from .prompt import _fmt_px, _fmt_vol


INITIAL_STRATEGY = """先用前日高低点、当日开盘区间、VWAP 和已完成的高周期结构判断趋势或震荡。
趋势中等回踩确认，反转先看流动性扫荡后收回和结构转折；证据矛盾时观望，并说明还缺哪个信号。
入场前确定结构失效位与下一处目标，计算扣费后的空间。持仓后只在结构变化时更新保护或退出。"""


def build_agent_system_prompt(day_context, tf=3, n_bars=130, capital=10000.0, max_tool_steps=8, strategy=None):
    strategy_text = (strategy or INITIAL_STRATEGY).strip()
    return f"""你负责 SPY 日内模拟交易，初始资金 ${capital:,.2f}，今日共 {n_bars} 根 {tf} 分钟 K 线。每根收盘只会收到当前 K 线：账户、持仓、挂单、购买力和被动成交通知用 get_state 查，历史与更大周期 K 线用 get_bars 查。

{strategy_text}

交易规则：净头寸制，订单最早下一根生效，成交价、滑点与手续费按交易所规则计算，15:59 强平；入场附带止盈止损成交后生成 OCO 保护单，同根都触发先止损，原仓全平或反手时旧只减仓挂单自动撤销。
风控：净持仓与在途开仓挂单合计不超过 2 倍权益；每笔按机会质量选购买力上限的 30% / 50% / 100% 作为总敞口目标，预计止损风险超过权益 2% 时逐档降级，最低档仍超标则放弃或减量。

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


def build_agent_bar_prompt(bar):
    """第 i 根 K 线收盘后推给 agent 的唯一行情消息：只有当前 K 线本身。

    账户与持仓、挂单、被动成交通知由 get_state 工具查询；历史与高周期 K 线由 get_bars 工具查询。
    """
    return (f"【当前 K 线】{bar['time']} ET  开 {_fmt_px(bar['open'])}  高 {_fmt_px(bar['high'])}  "
            f"低 {_fmt_px(bar['low'])}  收 {_fmt_px(bar['close'])}  量 {_fmt_vol(bar['volume'])}")
