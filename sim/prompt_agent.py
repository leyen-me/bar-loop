# -*- coding: utf-8 -*-
"""tool-call agent 的提示词：系统提示（策略/工具协议/交易规则/当日静态信息）与逐 bar 行情消息。"""
from .prompt import _fmt_px, _fmt_vol


INITIAL_STRATEGY = """先用前日高低点、当日开盘区间、VWAP 和已完成的高周期结构判断趋势或震荡。
趋势中等回踩确认，反转先看流动性扫荡后收回和结构转折；证据矛盾时观望，并说明还缺哪个信号。
入场前确定结构失效位与下一处目标，计算扣费后的空间。持仓后只在结构变化时更新保护或退出。"""


def build_agent_system_prompt(day_context, tf=3, n_bars=130, capital=10000.0, max_tool_steps=8, strategy=None):
    strategy_text = (strategy or INITIAL_STRATEGY).strip()
    return f"""你负责 SPY 日内模拟交易。初始资金 ${capital:,.2f}，本次共 {n_bars} 根 {tf} 分钟 K 线。
目标是在固定风控下改善扣费后的交易表现。本轮内保持策略一致。只用决策时已知的数据；未完成的高周期 K 线仍可能变化。

【本轮策略】
{strategy_text}

【固定执行协议】
每根 K 线收盘后你只会收到当前 K 线本身（时间、开高低收、成交量）。先用 get_state 查看账户、持仓、挂单、
购买力与本根 K 线的被动成交通知；需要历史或更大周期结构时用 get_bars 查询，再按本轮策略决策。
工具参数以随请求提供的定义为准。查询用 get_bars / get_state，交易用 place_order / modify_order / cancel_order / cancel_all / close_position。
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


def build_agent_bar_prompt(bar):
    """第 i 根 K 线收盘后推给 agent 的唯一行情消息：只有当前 K 线本身。

    账户与持仓、挂单、被动成交通知由 get_state 工具查询；历史与高周期 K 线由 get_bars 工具查询。
    """
    return (f"【当前 K 线】{bar['time']} ET  开 {_fmt_px(bar['open'])}  高 {_fmt_px(bar['high'])}  "
            f"低 {_fmt_px(bar['low'])}  收 {_fmt_px(bar['close'])}  量 {_fmt_vol(bar['volume'])}")
