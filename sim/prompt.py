# -*- coding: utf-8 -*-
"""提示词构造与决策 JSON 解析。

- build_day_context / build_system_prompt：每个交易日固定不变的静态前缀（利于 prompt 缓存）
- build_bar_prompt：每根 K 线收盘后的动态上下文
- parse_decision：从模型回复中提取 JSON 决策
- build_summary_messages：收盘后的复盘提示词
"""
import datetime as dt
import json
import re

WEEKDAYS = "一二三四五六日"


# --------------------------------------------------------------------------- #
# 静态部分
# --------------------------------------------------------------------------- #
def build_day_context(dataset, date, bars):
    """当日静态背景：前 5 日线、上一交易日 15m、今日跳空。全部来自 < date 的历史数据。"""
    lines = []
    wd = WEEKDAYS[dt.date.fromisoformat(date).weekday()]
    tf = dataset.tf
    lines.append(
        f"## 今日静态信息\n交易日：{date}（周{wd}），标的 SPY（美股 ETF），{tf} 分钟 K 线，"
        f"常规时段 09:30–15:59 美东时间（ET，下同）。"
    )

    prev_daily = dataset.daily_before(date, 5)
    if prev_daily:
        lines.append("\n### 前 5 个交易日日线")
        lines.append("日期        开盘      最高      最低      收盘      成交量          涨跌幅")
        prev_c = None
        for d in prev_daily:
            chg = f"{(d['close'] / prev_c - 1) * 100:+.2f}%" if prev_c else "-"
            lines.append(
                f"{d['date']}  {d['open']:>8.2f}  {d['high']:>8.2f}  {d['low']:>8.2f}  "
                f"{d['close']:>8.2f}  {d['volume']:>13,}  {chg:>7}"
            )
            prev_c = d["close"]

    pd, prev15 = dataset.prev_day_15m(date)
    if prev15:
        lines.append(f"\n### 上一交易日（{pd}）15 分钟 K 线，共 {len(prev15)} 根")
        lines.append("时间   开盘      最高      最低      收盘      成交量")
        for t, o, h, l, c, v in prev15:
            lines.append(f"{t}  {o:>8.2f}  {h:>8.2f}  {l:>8.2f}  {c:>8.2f}  {v:>11,}")
    else:
        lines.append(
            "\n### 上一交易日 15 分钟 K 线\n（本地分钟数据从 2023-12-01 开始，今日之前没有分钟明细，"
            "只能用上方的日线高低点作为前日支撑阻力参考。）"
        )

    if prev_daily:
        y = prev_daily[-1]
        rng = y["high"] - y["low"]
        lines.append(
            "\n### 昨日关键位（流动性参考位）\n"
            f"昨日（{y['date']}）开盘 PDO {y['open']:.2f}｜最高 PDH {y['high']:.2f}｜最低 PDL {y['low']:.2f}｜收盘 PDC {y['close']:.2f}｜"
            f"振幅 {rng:.2f}（{rng / y['open'] * 100:.2f}%）｜成交量 {y['volume']:,}\n"
            "- PDH / PDL 是昨日高点、低点处的买方 / 卖方流动性池所在，常成为今日的流动性目标，或被扫掉后收回形成反转的位置；"
            "PDO / PDC 与今日开盘形成的跳空缺口也常被回补。\n"
            "- 判断流动性时优先看：今日价格相对 PDH / PDL / PDC 的位置、是否扫掉这些位置后收回，以及上方“昨日 15 分钟 K 线”的摆动高低点。"
        )
    if prev_daily:
        pc = prev_daily[-1]["close"]
        o = bars[0]["open"]
        lines.append(
            f"\n### 今日开盘\n今开 {o:.2f}，前收 {pc:.2f}，跳空 {o - pc:+.2f}（{(o / pc - 1) * 100:+.2f}%）。"
        )
    return "\n".join(lines)


def build_system_prompt(day_context, tf=3, n_bars=130, experience=None):
    exp_block = ""
    if experience and experience.strip():
        exp_block = (
            "# 过往经验（来自此前对同一交易日的复盘教训，务必逐条遵守）\n"
            + experience.strip()
            + "\n\n"
        )
    return f"""你是一名专业的美股日内交易员，交易风格是 SMC（聪明钱概念）+ 价格行为。你在一个模拟盘环境中独立交易 SPY，回放某一个交易日的 {tf} 分钟盘中行情，初始资金 $10,000。你的目标是在控制风险的前提下取得正收益。

# 模拟盘规则
1. 你交易的是 {tf} 分钟 K 线：每根 K 线收盘后你做一次决策，决策在下一根 K 线生效，全天共 {n_bars} 根（09:30 起，15:59 结束）。你看不到未来任何数据。K 线的最高/最低价是该 {tf} 分钟区间内的极值，区间内的先后路径未知；止损与止盈在同一根 K 线内都被触及时，一律按止损成交（保守假设）。
   你每根 K 线都会收到：当前 {tf} 分钟 K 线、今日已走出的 15 分钟 K 线、最近若干根 {tf} 分钟 K 线、今日高低点/VWAP/开盘区间、账户与持仓状态。
2. 可用的 action：
   - "buy" / "sell"：市价开多 / 开空（仅在空仓时可用）。下一根 K 线开盘成交：买入价 = 开盘 + 0.01，卖出价 = 开盘 - 0.01（滑点）。必须带 qty。
   - "buy_limit" / "sell_limit"：限价挂单，仅空仓时可用，当日有效。买单在 K 线最低价 ≤ 限价时成交（成交价 = min(限价, 开盘)）；卖单在最高价 ≥ 限价时成交（成交价 = max(限价, 开盘)）。必须带 qty 与 limit_price；买入限价必须低于当前价，卖出限价必须高于当前价。
   - "close"：下一根 K 线开盘平掉全部持仓（含 0.01 滑点）。
   - "modify"：修改当前持仓的止损 / 止盈（下一根 K 线起生效），可只给其中一个；传 null 表示取消该保护单。
   - "cancel"：撤销未成交的限价单，必须带 order_id（整数）或 "all"。
   - "hold"：不操作。
3. 止损 / 止盈：开仓（buy/sell/buy_limit/sell_limit）时可附带 stop_loss 和/或 take_profit，作为保护单跟随持仓，从开仓的下一根 K 线起生效。止损触发后按 "min(开盘, 止损)-0.01"（多头）/ "max(开盘, 止损)+0.01"（空头）成交；止盈按限价成交（若开盘已跳空越过止盈则按开盘价成交）。同一根 K 线内止损和止盈都被触及时，按止损成交。
4. 同一时间只能持有一个方向的仓位，不能加仓、不能反手；平仓后才能再次开仓。
5. 手续费：每次成交 max($1, $0.005/股)。
6. 购买力：单笔开仓名义金额（qty × 价格）不得超过当前权益的 2 倍（约 2 倍杠杆）。
7. 数量 qty 为正整数，由你根据机会质量、止损距离和账户权益自行决定。建议单笔风险不超过权益的 1%（例如止损距离 $1 时交易 100 股，最大亏损约 $100），但这是建议不是硬限制。
8. 15:59 收盘时未平持仓按收盘价强制平仓（含滑点），未成交挂单自动撤销。不允许隔夜。
9. 如果指令不合法（如空仓 close、止损方向错误、超出购买力），会被拒绝并在下一根 K 线提示原因。

# 输出格式
只输出一个 JSON 对象，不要 markdown 代码块，不要任何多余文字：
{{"action":"hold|buy|sell|buy_limit|sell_limit|close|modify|cancel","qty":100,"limit_price":455.50,"stop_loss":454.00,"take_profit":459.00,"order_id":1,"reason":"简短理由"}}
- 不适用或不想设置的字段直接省略；reason 必填且尽量简短（一句话说明依据）。
- buy/sell/buy_limit/sell_limit：必填 qty、reason；limit 单必填 limit_price；stop_loss/take_profit 可选。
- modify：至少给出 stop_loss、take_profit 之一（可为 null）。
- hold：只需 action、reason。

# 交易思路（自行判断，不强制）
- 先判断大方向与市场结构：前一交易日高低点（PDH/PDL）、今日开盘与跳空、开盘区间、今日高低点、VWAP。
- SMC 常用概念：结构突破（BOS）与角色转换（CHoCH）、流动性扫荡（扫前高/前低后收回）、订单块（OB）、公允价值缺口（FVG）、溢价/折价区、诱导与反转。
- 价格行为：趋势与区间、关键 K 线（吞没、pin bar、内包突破）、量价配合、假突破。
- 只在有明确优势（结构 + 入场信号 + 合理止损）时出手；没有机会就 hold，不要为了交易而交易。手续费和滑点会侵蚀频繁交易。
- 每笔交易先想好失效点（止损）和目标，止损应放在结构真正失效的位置，而不是随意几个点。

{exp_block}{day_context}
"""


# --------------------------------------------------------------------------- #
# 动态部分（每根 K 线）
# --------------------------------------------------------------------------- #
def _fmt_px(x):
    return f"{x:.2f}"


def _fmt_vol(v):
    return f"{v:,}"


def _today_15m(bars, i, per_bucket):
    """截至第 i 根的今日 15 分钟 K 线（含当前形成中的那根）。per_bucket = 每根 15m 由几根源 K 线组成。"""
    out = []
    for k, b in enumerate(bars[: i + 1]):
        if k % per_bucket == 0:
            out.append([k // per_bucket, b["time"], b["open"], b["high"], b["low"], b["close"], b["volume"], 1])
        else:
            cur = out[-1]
            cur[3] = max(cur[3], b["high"])
            cur[4] = min(cur[4], b["low"])
            cur[5] = b["close"]
            cur[6] += b["volume"]
            cur[7] += 1
    return out


def build_bar_prompt(env, bars, i, action_log, last_msg=None, recent_n=20, tf=3):
    """第 i 根 K 线收盘后的动态上下文。"""
    bar = bars[i]
    up = bars[: i + 1]
    total = len(bars)
    remain = total - 1 - i
    per_15 = max(1, 15 // tf)  # 每根 15m 由几根 tf 分钟 K 线组成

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

    L = []
    L.append(
        f"【当前 K 线】{bar['time']} ET  开 {_fmt_px(bar['open'])}  "
        f"高 {_fmt_px(bar['high'])}  低 {_fmt_px(bar['low'])}  收 {_fmt_px(bar['close'])}  "
        f"量 {_fmt_vol(bar['volume'])}  （今日第 {i + 1}/{total} 根，距收盘 {remain * tf} 分钟）"
    )

    eq = env.equity(bar["close"])
    L.append(
        f"\n【账户】权益 ${eq:,.2f}（初始 ${env.capital:,.0f}，{'+' if eq >= env.capital else ''}{(eq / env.capital - 1) * 100:.2f}%）"
        f"｜现金 ${env.cash:,.2f}｜已实现 ${env.realized:+,.2f}｜累计手续费 ${env.total_fees:,.2f}"
    )
    if env.pos is None:
        L.append("【持仓】无")
    else:
        p = env.pos
        pnl = (bar["close"] - p["entry_price"]) * p["qty"] * p["side"]
        sl = _fmt_px(p["stop_loss"]) if p["stop_loss"] is not None else "无"
        tp = _fmt_px(p["take_profit"]) if p["take_profit"] is not None else "无"
        L.append(
            f"【持仓】{'多' if p['side'] > 0 else '空'} {p['qty']} 股 @ {p['entry_price']:.2f}"
            f"（{p['entry_time']} 入场）｜止损 {sl}｜止盈 {tp}｜浮动盈亏 ${pnl:+,.2f}"
        )
    if env.pending is None:
        L.append("【挂单】无")
    elif env.pending["type"] == "limit":
        p = env.pending
        sl = _fmt_px(p["stop_loss"]) if p["stop_loss"] is not None else "无"
        tp = _fmt_px(p["take_profit"]) if p["take_profit"] is not None else "无"
        L.append(
            f"【挂单】限价单#{p['id']} {'买入' if p['side'] > 0 else '卖出'} {p['qty']} 股 @ {p['limit_price']:.2f}"
            f"｜止损 {sl}｜止盈 {tp}（{p['placed_time']} 挂出）"
        )
    elif env.pending["type"] == "market":
        p = env.pending
        L.append(f"【挂单】市价单#{p['id']}（{'买入' if p['side'] > 0 else '卖出'} {p['qty']} 股，下一根开盘执行）")
    else:
        L.append(f"【挂单】平仓指令#{env.pending['id']}（下一根开盘执行）")

    L.append(
        f"\n【今日统计】开 {_fmt_px(o)}｜高 {_fmt_px(hi)}｜低 {_fmt_px(lo)}｜现价较今开 {chg:+.2f}%｜"
        f"VWAP {vwap:.2f}｜累计量 {_fmt_vol(vol_sum)}｜开盘区间(前15m) 高 {_fmt_px(or_hi)} 低 {_fmt_px(or_lo)}（{or_state}）"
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
        L.append(
            f"{b['time']}  {b['open']:>8.2f}  {b['high']:>8.2f}  {b['low']:>8.2f}  {b['close']:>8.2f}  {b['volume']:>9,}"
        )

    L.append("\n【你之前的操作】（最近几次非 hold 决策）")
    if action_log:
        for a in action_log[-5:]:
            L.append(a)
    else:
        L.append("（暂无）")

    if last_msg:
        L.append(f"\n【上一条指令结果】{last_msg}")
    if env.events:
        L.append("【本根 K 线事件】" + "；".join(env.events))
    elif last_msg != "hold":
        L.append("【本根 K 线事件】无成交")

    nxt = bars[i + 1]["time"] if i + 1 < total else None
    if nxt:
        L.append(f"\n请决策下一根 K 线（{nxt}）的操作。只输出一个 JSON 对象。")
    else:
        L.append("\n已收盘，请输出 {\"action\":\"hold\",\"reason\":\"收盘\"}")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def parse_decision(text):
    """返回 (dict, error)。成功时 error 为 None。"""
    if not text or not text.strip():
        return None, "回复为空"
    t = text.strip()
    m = _FENCE.search(t)
    if m:
        t = m.group(1).strip()
    s = t.find("{")
    e = t.rfind("}")
    if s < 0 or e < s:
        return None, "没有找到 JSON 对象"
    try:
        obj = json.loads(t[s:e + 1])
    except Exception as ex:
        return None, f"JSON 解析失败: {ex}"
    if not isinstance(obj, dict):
        return None, "输出不是 JSON 对象"
    if "action" not in obj:
        return None, "缺少 action 字段"
    obj["action"] = str(obj["action"]).strip().lower()
    return obj, None


# --------------------------------------------------------------------------- #
# 收盘复盘
# --------------------------------------------------------------------------- #
def build_summary_messages(date, bars, env, actions, metrics, tf=3):
    """actions: [{time, action, ok, msg, reason, decision}]；metrics: dict。"""
    o, c = bars[0]["open"], bars[-1]["close"]
    hi = max(b["high"] for b in bars)
    lo = min(b["low"] for b in bars)
    vol = sum(b["volume"] for b in bars)

    tl = []
    for a in actions:
        if a["action"] == "hold":
            continue
        d = a["decision"]
        params = []
        for k in ("qty", "limit_price", "stop_loss", "take_profit", "order_id"):
            if k in d and d[k] is not None:
                params.append(f"{k}={d[k]}")
        flag = "" if a["ok"] else " [被拒]"
        tl.append(f"{a['time']} {a['action']}{flag} {' '.join(params)}｜结果: {a['msg']}｜理由: {a['reason']}")

    trades_txt = []
    for t in env.trades:
        trades_txt.append(
            f"#{t['no']} {t['side']} {t['qty']} 股  入场 {t['entry_time']} @ {t['entry_price']:.3f} → "
            f"出场 {t['exit_time']} @ {t['exit_price']:.3f}（{t['exit_reason']}）净盈亏 ${t['net_pnl']:+.2f}"
        )

    n_hold = sum(1 for a in actions if a["action"] == "hold")
    n_other = len(actions) - n_hold

    user = f"""今天是 {date}，SPY {tf} 分钟模拟盘已收盘。以下是今天的完整记录。

## 当日行情
开盘 {o:.2f}，最高 {hi:.2f}，最低 {lo:.2f}，收盘 {c:.2f}，较开盘 {(c / o - 1) * 100:+.2f}%，振幅 {(hi - lo) / o * 100:.2f}%，成交量 {vol:,}。
买入持有基准（开盘买入、收盘卖出）：{(c / o - 1) * 100:+.2f}%。

## 账户结果
初始权益 ${env.capital:,.2f} → 最终权益 ${metrics['final_equity']:,.2f}，净盈亏 ${metrics['net_pnl']:+,.2f}（{metrics['return_pct']:+.2f}%）。
手续费合计 ${env.total_fees:,.2f}；平仓交易 {metrics['num_trades']} 笔；最大回撤 {metrics['max_drawdown_pct']:.2f}%。

## 成交明细
{chr(10).join(trades_txt) if trades_txt else '（今天没有成交，始终空仓）'}

## 非 hold 决策时间线（共 {n_other} 条；另有 {n_hold} 次 hold）
{chr(10).join(tl) if tl else '（今天全部是 hold）'}

请以当天交易员的身份，写一份中文 Markdown 复盘，要求具体、诚实、可执行，包含以下小节：
## 1. 今日行情与结构回顾（SMC / 价格行为视角：关键位、结构转折、流动性行为）
## 2. 逐笔交易复盘（入场依据是否成立、止损止盈与仓位是否合理、盈亏归因：策略还是运气）
## 3. 做对了什么、做错了什么（尽量具体到时间点）
## 4. 错过的机会与不该做的交易（包括一直 hold 的原因是否合理）
## 5. 明天要执行的 3 条规则改进
## 6. 一句话总结

篇幅要求（重要）：全文控制在 1200~1800 字以内；第 2 节用紧凑表格每笔一行、评价不超过两句；只写最有价值的观察，不要复述上面已给出的全部数据。请简洁思考、直接动笔。
只输出 Markdown 正文，不要开场白。"""
    return [
        {"role": "system", "content": "你是一名专业的美股日内交易员，刚刚结束今天的模拟盘交易，正在做收盘复盘。你的复盘要对自己的真实决策负责，具体、诚实、有反思深度。"},
        {"role": "user", "content": user},
    ]


def build_lessons_messages(date, summary_text, prev_experience=None):
    """把本次复盘提炼成可迁移的交易纪律，并与已有经验合并。返回 messages。"""
    system = (
        "你是一名交易教练。你的任务是把一次模拟盘复盘中的错误和教训，提炼成可迁移的“交易纪律”，"
        "供同一交易员重做该交易日行情时逐条遵守，并与已有经验合并。\n"
        "要求：\n"
        "1. 只保留能指导未来决策的通用规则，写成“当……时，应……；若……则……”（触发条件 → 动作 → 必要时失效/解锁条件）。"
        "每条必须能用当前系统提供的数据判断：K 线 OHLCV、VWAP、ATR14(3m)、今日高/低、开盘区间、前日高/低、15 分钟结构、"
        "账户与挂单、距收盘剩余根数。不要引用系统没提供又难以心算的指标（如 RSI、MACD、均线、盘口、新闻）。\n"
        "2. 严禁写入带未来信息的事后结论：不得出现具体价位、具体时点行情（例如“11:00 扫低后反转”“不要在 459.10 追多”），"
        "也不得描述当天走势结果。\n"
        "3. 不要发明复盘里没有的精确数字阈值。必须量化时优先用相对概念（R 倍数、VWAP、前高前低、开盘区间、ATR 倍数、"
        "距收盘剩余根数）；确需数字时保持简单（如 1R、2 次、30 分钟），不要出现“±0.35%”“0.15–0.20”这类拍脑袋的精确常数。\n"
        "4. 避免绝对化措辞（“唯一”“禁止任何”“永不”“一律”）。倾向性规则必须写明例外或解锁条件"
        "（例如“出现反向 CHoCH/BOS 后解除”“震荡转趋势时恢复”）。\n"
        "5. 同一意思只保留一条，合并相似条目；编号条目总数不超过 12 条；按“风控 > 入场 > 出场 > 频率与记录”的重要性排序。\n"
        "6. 与已有经验合并：本轮没有反驳、仍然成立的旧规则要保留；被本轮结果反驳或与风控冲突的删除或改写；新教训插入对应分组。"
        "不要为了凑数保留重复条目或空话。仓位比例只允许系统规定的 30% / 50% / 100% 三档（占购买力上限）："
        "仓位类规则只能写“什么信号用哪一档”的选用标准，不得另设其它比例，也不得写“永远轻仓/禁止用满”之类与三档制冲突的话。\n"
        "7. 输出格式：只输出下面这种分组的 Markdown（分组标题保留，编号连续，没有内容的分组可以省略），不要任何额外解释：\n"
        "## 方向判断与市场状态\n1. ……\n## 入场信号\n2. ……\n## 止损、仓位与保护单\n3. ……\n"
        "## 止盈与持仓管理\n4. ……\n## 交易频率与执行纪律\n5. ……"
    )
    user = (
        f"【已有经验】\n{prev_experience.strip() if prev_experience and prev_experience.strip() else '（暂无）'}\n\n"
        f"【本次复盘（{date}）】\n{summary_text.strip()}\n\n"
        "请直接输出合并后的分组规则列表。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
