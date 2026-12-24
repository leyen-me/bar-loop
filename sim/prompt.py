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
            "# 悟道（你自己从前几轮复盘里悟出的交易心得，请内化于心、据此行事）\n"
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
def build_summary_messages(date, bars, env, actions, metrics, tf=3, strategy=None):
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

    review_target = ("用决策当时可见的信息检查本轮策略。举出支持或反驳某条规则的记录，区分策略、执行与样本不足。"
                     if strategy else "明天要执行的 3 条规则改进")
    strategy_block = f"本轮实际策略：\n{strategy}\n" if strategy else ""
    user = f"""今天是 {date}，SPY {tf} 分钟模拟盘已收盘。以下是今天的记录。
{strategy_block}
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
## 5. {review_target}
## 6. 一句话总结

篇幅要求（重要）：全文控制在 1200~1800 字以内；第 2 节用紧凑表格每笔一行、评价不超过两句；只写最有价值的观察，不要复述上面已给出的全部数据。请简洁思考、直接动笔。
只输出 Markdown 正文，不要开场白。"""
    return [
        {"role": "system", "content": "你是一名专业的美股日内交易员，刚刚结束今天的模拟盘交易，正在做收盘复盘。你的复盘要对自己的真实决策负责，具体、诚实、有反思深度。"},
        {"role": "user", "content": user},
    ]


STYLE_WUDAO = (
    "用第一人称“我”，以现代汉语写成一段连贯的“悟道”式心得（2~5 句，约 100~220 字），"
    "笔法凝练如箴言、可略带文言意味。重在“悟”不在“列”：点出自己反复栽跟头的病根"
    "（如闲不住的手、怕回撤而掐断利润、亏了不肯认、看对却拿不住、用追高伪装不追高……），"
    "并给出对应的处世之道；可有几处朴素的纪律（如“进场前先想好哪里错了就走”“趋势里让利润奔跑”），但不要写成操作手册。"
)
STYLE_WENYAN = (
    "以浅近文言（半文半白）写一段箴言式心得：第一人称，2~5 句，约 50~140 字，可仿《孙子》《菜根谭》笔法，"
    "如“势顺则持，势败则走；止损既定，勿数移之；手闲则妄动，妄动则损”。须言简意赅、直指病根与对治之道，"
    "让交易员一读即懂并能落到决策；忌生僻典故、忌堆砌辞藻、忌空洞口号。"
)
WUDAO_EXAMPLE = (
    "我总想在每一段波动里都赚到钱，结果在最该拿住时急着落袋，在最该认错时又舍不得走。"
    "其实机会是等来的，不是找来的；进场前先想好哪里算错，错了就走，对了就让利润多跑一会儿。"
    "我最大的对手不是行情，是闲不住的手和不肯认错的心。"
)


def build_lessons_messages(date, summary_text, prev_experience=None, style="wenyan"):
    """把本次复盘融成一段“悟道”式交易心得（几句话，非条目），并与已有心得融合。返回 messages。

    style: "wenyan"（浅近文言，默认）或 "wudao"（现代汉语第一人称心得）。
    """
    style_txt = STYLE_WENYAN if style == "wenyan" else STYLE_WUDAO
    system = (
        "你是一位走过弯路的交易者兼教练。你的任务不是列规则清单，而是把一次模拟盘复盘里的错误，"
        "融成一段“悟道”式的心得：寥寥数句，说透自己在交易里反复栽跟头的根源以及往后怎么对待，"
        "让交易员读完能“摸清自己”。\n"
        "要求：\n"
        f"1. {style_txt}\n"
        "2. 禁止编号、禁止项目符号、禁止小标题、禁止“规则一/二”式写法；只写成一段正文。\n"
        "3. 严禁具体价位、具体日期或时点行情（如“11:00 扫低后反转”“不要在 459.10 追多”），也不要描述当天走势结果；"
        "不要引用系统没有的指标，不要写精确的百分比或点数阈值。\n"
        "4. 与已有心得融合：保留其中仍然成立、仍然警醒人的句子，把本次的新教训化进去，重写成一段更凝练的心得；"
        "有冲突时以风控与顺势为先。仓位三档（购买力上限的 30%/50%/100%）是系统规定，不必在心得里复述。\n"
        "5. 只输出这段心得正文，不要标题、不要解释、不要客套话。\n"
        f"风格示例（仅示意语感，内容勿照抄）：“{WUDAO_EXAMPLE}”"
    )
    user = (
        f"【已有心得】\n{prev_experience.strip() if prev_experience and prev_experience.strip() else '（暂无）'}\n\n"
        f"【本次复盘（{date}）】\n{summary_text.strip()}\n\n"
        "请把两者融成一段新的心得（只输出正文）。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
