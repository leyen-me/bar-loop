# -*- coding: utf-8 -*-
"""tool-call agent 的工具：行情查询（严格因果，只返回 ≤ 当前时点的数据）+ 交易操作。"""
import bisect
import csv
import datetime as dt
import json
import os

from .env import DATA_DIR

M1_CSV = os.path.join(DATA_DIR, "SPY_1m_intraday.csv")
TF_MAP = {"1m": 1, "3m": 3, "5m": 5, "15m": 15}


class BarProvider:
    """从 1 分钟数据现场合成任意周期的历史 K 线，按截止时间严格截断（防未来函数）。"""

    def __init__(self, m1_csv=M1_CSV):
        self.by_date = {}
        with open(m1_csv, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                et = r["datetime_et"]
                self.by_date.setdefault(et[:10], []).append({
                    "dt": dt.datetime.fromisoformat(et), "date": et[:10], "time": et[11:16],
                    "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
                    "close": float(r["close"]), "volume": int(r["volume"]),
                })
        self.dates = sorted(self.by_date)
        self._cache = {}  # tf2 -> (ends[list[datetime]], buckets[list[dict]])

    def _build(self, tf2):
        if tf2 in self._cache:
            return self._cache[tf2]
        buckets = []
        cur = None
        for d in self.dates:
            for b in self.by_date[d]:
                sess = b["dt"].hour * 60 + b["dt"].minute - (9 * 60 + 30)
                if sess < 0:
                    continue
                bidx = sess // tf2
                key = (d, bidx)
                if cur is None or cur["key"] != key:
                    start = dt.datetime.combine(b["dt"].date(), dt.time(9, 30), tzinfo=b["dt"].tzinfo) + dt.timedelta(minutes=bidx * tf2)
                    cur = {"key": key, "date": d, "time": start.strftime("%H:%M"),
                           "end": start + dt.timedelta(minutes=tf2),
                           "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "volume": b["volume"]}
                    buckets.append(cur)
                else:
                    cur["high"] = max(cur["high"], b["high"])
                    cur["low"] = min(cur["low"], b["low"])
                    cur["close"] = b["close"]
                    cur["volume"] += b["volume"]
        ends = [b["end"] for b in buckets]
        self._cache[tf2] = (ends, buckets)
        return ends, buckets

    def get_bars(self, tf_label, cutoff_dt, count=20, offset=0):
        tf2 = TF_MAP[tf_label]
        ends, buckets = self._build(tf2)
        hi = bisect.bisect_right(ends, cutoff_dt)  # 只取已完成的 K 线
        lo = max(0, hi - offset - count)
        end_i = max(0, hi - offset)
        part = buckets[lo:end_i]
        if not part:
            return f"（{tf_label} 在截止时间前没有已完成的 K 线）"
        multi_day = part[0]["date"] != part[-1]["date"]
        lines = [f"{tf_label} K 线（已完成的最近 {len(part)} 根，最新在最后；offset={offset}）"]
        if multi_day:
            lines.append("日期        时间   开盘      最高      最低      收盘      成交量")
            for b in part:
                lines.append(f"{b['date']}  {b['time']}  {b['open']:>8.2f}  {b['high']:>8.2f}  {b['low']:>8.2f}  {b['close']:>8.2f}  {b['volume']:>11,}")
        else:
            lines.append("时间   开盘      最高      最低      收盘      成交量")
            for b in part:
                lines.append(f"{b['time']}  {b['open']:>8.2f}  {b['high']:>8.2f}  {b['low']:>8.2f}  {b['close']:>8.2f}  {b['volume']:>11,}")
        return "\n".join(lines)


TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "get_bars",
        "description": "查询历史 K 线（仅返回截至当前已完成 K 线的数据，可用于看更大周期结构或更长的 3 分钟历史）。",
        "parameters": {"type": "object", "properties": {
            "timeframe": {"type": "string", "enum": ["1m", "3m", "5m", "15m"], "description": "K 线周期"},
            "count": {"type": "integer", "description": "返回根数，1~100，默认 20"},
            "offset": {"type": "integer", "description": "跳过最新几根，默认 0"},
        }, "required": ["timeframe"]}}},
    {"type": "function", "function": {
        "name": "place_order",
        "description": ("提交订单（任何下单/加减仓/反手都必须用本工具）。market=下一根K线开盘成交；"
                        "limit=限价挂单；stop=触发价触及后按市价成交（止损或突破入场）。"
                        "默认新开/增加净头寸，reduce_only=true 时只用于平掉/减少现有持仓。"
                        "可附带 stop_loss / take_profit，成交后自动生成 OCO 保护单（下一根起生效）。订单当日有效。"),
        "parameters": {"type": "object", "properties": {
            "order_type": {"type": "string", "enum": ["market", "limit", "stop"]},
            "side": {"type": "string", "enum": ["buy", "sell"]},
            "qty": {"type": "integer", "description": "股数（正整数），由你根据风险自行决定"},
            "price": {"type": "number", "description": "limit 的限价 / stop 的触发价（market 不需要）"},
            "stop_loss": {"type": "number", "description": "可选，止损价（仅开仓单）"},
            "take_profit": {"type": "number", "description": "可选，止盈价（仅开仓单）"},
            "reduce_only": {"type": "boolean", "description": "true=只减仓（平仓/止损/分批止盈）"},
            "reason": {"type": "string", "description": "下单依据，一句话"},
        }, "required": ["order_type", "side", "qty", "reason"]}}},
    {"type": "function", "function": {
        "name": "modify_order",
        "description": "修改未成交的挂单（限价单或止损/止盈单）：可改价格、数量；开仓挂单还可同时修改成交后附带的 stop_loss / take_profit（无需撤单重下）。",
        "parameters": {"type": "object", "properties": {
            "order_id": {"type": "integer"},
            "price": {"type": "number", "description": "新的限价 / 触发价"},
            "qty": {"type": "integer", "description": "新的股数"},
            "stop_loss": {"type": "number", "description": "可选，开仓挂单的新附带止损价"},
            "take_profit": {"type": "number", "description": "可选，开仓挂单的新附带止盈价"},
        }, "required": ["order_id"]}}},
    {"type": "function", "function": {
        "name": "cancel_order",
        "description": "撤销指定未成交挂单（OCO 同组挂单会一并撤销）。",
        "parameters": {"type": "object", "properties": {"order_id": {"type": "integer"}}, "required": ["order_id"]}}},
    {"type": "function", "function": {
        "name": "cancel_all",
        "description": "撤销全部未成交挂单。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "close_position",
        "description": "市价平掉全部或部分持仓（下一根 K 线开盘成交，可多次部分平仓）。",
        "parameters": {"type": "object", "properties": {
            "qty": {"type": "integer", "description": "要平的股数，省略表示全部平仓"},
            "reason": {"type": "string"},
        }, "required": ["reason"]}}},
    {"type": "function", "function": {
        "name": "get_state",
        "description": "查看当前账户、持仓、全部挂单、购买力与本根 K 线的被动成交通知。每根 K 线收盘后应先调用一次。",
        "parameters": {"type": "object", "properties": {}}}},
]


class ToolBox:
    def __init__(self, exchange, provider, tf_minutes=3):
        self.ex = exchange
        self.provider = provider
        self.tf = tf_minutes

    def execute(self, name, arguments, i, bar):
        """执行一个工具调用，返回给模型看的文本结果。任何异常都转成错误文本，不中断循环。"""
        try:
            args = arguments
            if isinstance(args, str):
                args = json.loads(args) if args.strip() else {}
            if not isinstance(args, dict):
                return f"错误：参数必须是 JSON 对象，收到 {args!r}"
            fn = getattr(self, "tool_" + name, None)
            if fn is None:
                return f"错误：未知工具 {name}"
            return fn(i, bar, **args)
        except json.JSONDecodeError as ex:
            return f"错误：参数不是合法 JSON（{ex}）。原始参数：{str(arguments)[:200]}"
        except TypeError as ex:
            return f"错误：参数不匹配（{ex}）。请检查工具定义中的参数名与类型。"
        except Exception as ex:
            return f"错误：{type(ex).__name__}: {ex}"

    # ---- 工具实现 ----
    def tool_get_bars(self, i, bar, timeframe="3m", count=20, offset=0):
        if timeframe not in TF_MAP:
            return "错误：timeframe 必须是 1m / 3m / 5m / 15m"
        count = max(1, min(100, int(count or 20)))
        offset = max(0, min(1000, int(offset or 0)))
        cutoff = dt.datetime.fromisoformat(bar["et"]) + dt.timedelta(minutes=self.tf)
        return self.provider.get_bars(timeframe, cutoff, count, offset)

    def tool_place_order(self, i, bar, order_type=None, side=None, qty=None, price=None, stop_loss=None,
                         take_profit=None, reduce_only=False, reason=""):
        ok, msg, oid = self.ex.place_order(side=side, order_type=order_type, qty=qty, price=price,
                                            stop_loss=stop_loss, take_profit=take_profit,
                                            reduce_only=reduce_only, reason=reason, bar=bar, i=i)
        return ("成功：" if ok else "被拒绝：") + msg

    def tool_modify_order(self, i, bar, order_id=None, price=None, qty=None, stop_loss=None, take_profit=None):
        ok, msg = self.ex.modify_order(order_id, price=price, qty=qty, stop_loss=stop_loss,
                                        take_profit=take_profit, bar=bar, i=i)
        return ("成功：" if ok else "失败：") + msg

    def tool_cancel_order(self, i, bar, order_id=None):
        ok, msg = self.ex.cancel_order(order_id)
        return ("成功：" if ok else "失败：") + msg

    def tool_cancel_all(self, i, bar):
        ok, msg = self.ex.cancel_all()
        return ("成功：" if ok else "失败：") + msg

    def tool_close_position(self, i, bar, qty=None, reason=""):
        ok, msg = self.ex.close_position(qty=qty, reason=reason, bar=bar, i=i)
        return ("成功：" if ok else "失败：") + msg

    def tool_get_state(self, i, bar):
        out = f"当前 K 线：{bar['time']} ET，收盘 {bar['close']:.2f}\n" + self.ex.describe_account(bar["close"])
        if self.ex.notices:
            from .prompt_agent import format_notice_block
            out += "\n\n" + format_notice_block(self.ex.notices)
        return out
