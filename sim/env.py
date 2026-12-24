# -*- coding: utf-8 -*-
"""逐 bar 模拟撮合环境 + 数据加载。

时间线（第 i 根 1 分钟 K 线）：
  1. 先执行上一根 K 线收盘后提交的指令（市价单 / 限价单 / close），按第 i 根开盘及高低价撮合；
  2. 对 entry_idx < i 的持仓检查止损 / 止盈（同一根内两者都触发时按止损优先）；
  3. 第 i 根收盘后由 agent 做决策，指令在第 i+1 根生效。

规则摘要：
- 市价单：下一根开盘成交，买 +0.01 / 卖 -0.01 滑点。
- 限价单：买单 bar.low <= limit 成交，成交价 min(limit, open)；卖单 bar.high >= limit 成交，成交价 max(limit, open)；当日有效。
- 止损：触发后按 min(open, stop)-0.01（多）/ max(open, stop)+0.01（空）成交；止盈按限价成交（跳空穿越则按开盘价，更优）。
- 止损 / 止盈从开仓的下一根 K 线起生效；entry_idx == i 的那根 K 线内不触发。
- 同一时间只允许一个持仓、一个挂单；不允许加仓 / 反手。
- 手续费：每次成交 max(commission_min, commission_per_share * qty)。
- 购买力：开仓名义金额 <= max_leverage * 当前权益。
- 15:59 收盘：未平持仓按收盘价 ± 滑点强平，未成交挂单撤销。
"""
import csv
import datetime as dt
import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
DAILY_CSV = os.path.join(DATA_DIR, "SPY_daily.csv")

_INVALID = object()

REASON_LABELS = {
    "manual": "手动平仓",
    "stop_loss": "止损",
    "take_profit": "止盈",
    "eod": "收盘强平",
}


# --------------------------------------------------------------------------- #
# 数据
# --------------------------------------------------------------------------- #
def _to_bar(r):
    et = r["datetime_et"]
    return {
        "et": et,
        "date": et[:10],
        "time": et[11:16],
        "open": float(r["open"]),
        "high": float(r["high"]),
        "low": float(r["low"]),
        "close": float(r["close"]),
        "volume": int(r["volume"]),
        "turnover": float(r["turnover"]),
    }


class Dataset:
    """加载 N 分钟数据（data/SPY_<tf>m_intraday.csv，tf 默认 3）与日线数据。"""

    def __init__(self, tf=3, data_dir=DATA_DIR, daily_csv=DAILY_CSV):
        self.tf = tf
        csv_path = os.path.join(data_dir, "SPY_1m_intraday.csv" if tf == 1 else f"SPY_{tf}m_intraday.csv")
        self.bars_by_date = {}
        with open(csv_path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                b = _to_bar(r)
                self.bars_by_date.setdefault(b["date"], []).append(b)
        self.dates = sorted(self.bars_by_date)
        self.daily = []
        if os.path.exists(daily_csv):
            with open(daily_csv, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    self.daily.append({
                        "date": r["date"],
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                        "volume": int(r["volume"]),
                        "turnover": float(r["turnover"]),
                    })
            self.daily.sort(key=lambda x: x["date"])

    def day(self, date):
        if date not in self.bars_by_date:
            raise KeyError(f"{self.tf} 分钟数据中没有 {date}")
        return self.bars_by_date[date]

    def daily_before(self, date, n=5):
        return [d for d in self.daily if d["date"] < date][-n:]

    def prev_day_15m(self, date):
        """上一交易日的 15 分钟 K 线；没有上一交易日数据时返回 (None, [])。"""
        prev = [d for d in self.dates if d < date]
        if not prev:
            return None, []
        pd = prev[-1]
        bars = self.bars_by_date[pd]
        step = max(1, 15 // self.tf)  # 每根 15m 由几根源 K 线合成
        return pd, resample_bars(bars, step, include_partial=True)


def resample_bars(bars, bars_per_bucket, include_partial=True):
    """把一日内的源 bars 每 bars_per_bucket 根合成一根（时间桶从 09:30 对齐）；返回 (time, o, h, l, c, v)。"""
    out = []
    for i, b in enumerate(bars):
        if i % bars_per_bucket == 0:
            out.append([b["time"], b["open"], b["high"], b["low"], b["close"], b["volume"]])
        else:
            cur = out[-1]
            cur[2] = max(cur[2], b["high"])
            cur[3] = min(cur[3], b["low"])
            cur[4] = b["close"]
            cur[5] += b["volume"]
    if not include_partial and bars and len(bars) % bars_per_bucket != 0:
        out.pop()
    return [tuple(x) for x in out]


# --------------------------------------------------------------------------- #
# 模拟撮合
# --------------------------------------------------------------------------- #
def _as_number(v):
    """数字 / 数字字符串 -> float；None -> None；非法 -> _INVALID。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return _INVALID
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", "").replace("$", "")
        if s == "" or s.lower() == "null":
            return None
        try:
            return float(s)
        except ValueError:
            return _INVALID
    return _INVALID


class PaperEnv:
    def __init__(self, bars, capital=10000.0, slippage=0.01,
                 commission_per_share=0.005, commission_min=1.0, max_leverage=2.0):
        self.bars = bars
        self.capital = float(capital)
        self.cash = float(capital)
        self.slippage = slippage
        self.commission_per_share = commission_per_share
        self.commission_min = commission_min
        self.max_leverage = max_leverage

        self.pos = None       # {side, qty, entry_price, entry_time, entry_et, entry_idx, entry_fee, stop_loss, take_profit}
        self.pending = None   # {id, type: market|limit|close, side, qty, limit_price, stop_loss, take_profit, placed_time, placed_idx}
        self.next_id = 1
        self.trades = []
        self.realized = 0.0
        self.total_fees = 0.0
        self.events = []      # 当前 bar 发生的成交事件（给 agent 看）

    # ---- 账户 ----
    def equity(self, price):
        if self.pos is None:
            return self.cash
        return self.cash + self.pos["side"] * self.pos["qty"] * price

    def _fee(self, qty):
        return round(max(self.commission_min, self.commission_per_share * qty), 2)

    # ---- 成交 ----
    def _open_position(self, side, qty, price, bar, idx, stop_loss, take_profit, order_id, kind):
        fee = self._fee(qty)
        if side > 0:
            self.cash -= qty * price + fee
        else:
            self.cash += qty * price - fee
        self.total_fees += fee
        self.pos = {
            "side": side, "qty": qty, "entry_price": price,
            "entry_time": bar["time"], "entry_et": bar["et"], "entry_idx": idx,
            "entry_fee": fee, "stop_loss": stop_loss, "take_profit": take_profit,
        }
        sl = f"{stop_loss:.2f}" if stop_loss is not None else "无"
        tp = f"{take_profit:.2f}" if take_profit is not None else "无"
        self.events.append(
            f"成交: 订单#{order_id} {kind}{'买入' if side > 0 else '卖出'} {qty} 股 @ {price:.3f}，"
            f"手续费 ${fee:.2f}；止损 {sl}，止盈 {tp}"
        )

    def _close_position(self, price, bar, idx, reason):
        pos = self.pos
        side, qty = pos["side"], pos["qty"]
        fee = self._fee(qty)
        if side > 0:
            self.cash += qty * price - fee
        else:
            self.cash -= qty * price + fee
        self.total_fees += fee
        gross = (price - pos["entry_price"]) * qty * side
        fees = pos["entry_fee"] + fee
        net = gross - fees
        self.realized += net
        self.trades.append({
            "no": len(self.trades) + 1,
            "side": "long" if side > 0 else "short",
            "qty": qty,
            "entry_time": pos["entry_time"],
            "entry_price": pos["entry_price"],
            "exit_time": bar["time"],
            "exit_price": price,
            "exit_reason": reason,
            "stop_loss": pos["stop_loss"],
            "take_profit": pos["take_profit"],
            "gross_pnl": round(gross, 2),
            "fees": round(fees, 2),
            "net_pnl": round(net, 2),
        })
        self.events.append(
            f"平仓({REASON_LABELS.get(reason, reason)}): 订单#{pos.get('order_id', '-')} "
            f"{'多' if side > 0 else '空'} {qty} 股 @ {price:.3f}，"
            f"本笔净盈亏 ${net:+.2f}（含手续费 ${fees:.2f}）"
        )
        self.pos = None

    # ---- 每根 bar 开始时调用：执行挂单 + 检查止损止盈 ----
    def process_bar(self, i, bar):
        self.events = []
        o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]

        if self.pending is not None:
            p = self.pending
            if p["type"] == "market":
                side = p["side"]
                px = round(o + side * self.slippage, 3)
                self._open_position(side, p["qty"], px, bar, i, p["stop_loss"], p["take_profit"], p["id"], "市价")
                self.pending = None
            elif p["type"] == "limit":
                filled = False
                px = None
                if p["side"] > 0 and l <= p["limit_price"]:
                    px = round(min(p["limit_price"], o), 3)
                    filled = True
                elif p["side"] < 0 and h >= p["limit_price"]:
                    px = round(max(p["limit_price"], o), 3)
                    filled = True
                if filled:
                    self._open_position(p["side"], p["qty"], px, bar, i, p["stop_loss"], p["take_profit"], p["id"], "限价")
                    self.pending = None
            elif p["type"] == "close" and self.pos is not None:
                px = round(o - self.pos["side"] * self.slippage, 3)
                self._close_position(px, bar, i, "manual")
                self.pending = None

        # 止损 / 止盈：只对 entry_idx < i 的持仓生效
        if self.pos is not None and self.pos["entry_idx"] < i:
            pos = self.pos
            side = pos["side"]
            sl, tp = pos["stop_loss"], pos["take_profit"]
            if sl is not None and ((side > 0 and l <= sl) or (side < 0 and h >= sl)):
                px = round(min(o, sl) - self.slippage, 3) if side > 0 else round(max(o, sl) + self.slippage, 3)
                self._close_position(px, bar, i, "stop_loss")
            elif tp is not None and ((side > 0 and h >= tp) or (side < 0 and l <= tp)):
                px = round(max(o, tp), 3) if side > 0 else round(min(o, tp), 3)
                self._close_position(px, bar, i, "take_profit")

        return self.events

    # ---- bar i 收盘后调用：校验并挂上将在 bar i+1 生效的指令 ----
    def apply_decision(self, dec, bar, i):
        """返回 (ok, message)。ok=False 时 message 是拒绝原因，会展示给 agent。"""
        action = dec.get("action")
        close = bar["close"]
        reason = str(dec.get("reason", "") or "").strip()

        if action == "hold":
            return True, "hold"

        if action in ("buy", "sell", "buy_limit", "sell_limit"):
            if self.pos is not None:
                return False, "当前已有持仓，不能开新仓；离场用 close，调整保护单用 modify"
            if self.pending is not None:
                return False, f"已有挂单#{self.pending['id']}，如需改单请先 cancel"
            side = 1 if action in ("buy", "buy_limit") else -1
            is_limit = action.endswith("_limit")
            kind_cn = "买入" if side > 0 else "卖出"

            qty = _as_number(dec.get("qty"))
            if qty is _INVALID or qty is None or qty <= 0 or abs(qty - round(qty)) > 1e-9:
                return False, f"qty 必须是正整数，收到 {dec.get('qty')!r}"
            qty = int(round(qty))

            limit_price = None
            if is_limit:
                limit_price = _as_number(dec.get("limit_price"))
                if limit_price is _INVALID or limit_price is None or limit_price <= 0:
                    return False, f"限价单必须给出正的 limit_price，收到 {dec.get('limit_price')!r}"
                if side > 0 and limit_price >= close:
                    return False, f"限价买入价 {limit_price} 必须低于当前价 {close}（高于等于当前价请直接用 buy 市价单）"
                if side < 0 and limit_price <= close:
                    return False, f"限价卖出价 {limit_price} 必须高于当前价 {close}（低于等于当前价请直接用 sell 市价单）"
                ref = limit_price
            else:
                ref = close

            sl = _as_number(dec.get("stop_loss"))
            tp = _as_number(dec.get("take_profit"))
            if sl is _INVALID or tp is _INVALID:
                return False, "stop_loss / take_profit 必须是数字或 null"
            if sl is not None:
                if sl <= 0:
                    return False, "stop_loss 必须为正数"
                if side > 0 and sl >= ref:
                    return False, f"做多的止损 {sl} 必须低于{'限价' if is_limit else '当前价'} {ref}"
                if side < 0 and sl <= ref:
                    return False, f"做空的止损 {sl} 必须高于{'限价' if is_limit else '当前价'} {ref}"
            if tp is not None:
                if tp <= 0:
                    return False, "take_profit 必须为正数"
                if side > 0 and tp <= ref:
                    return False, f"做多的止盈 {tp} 必须高于{'限价' if is_limit else '当前价'} {ref}"
                if side < 0 and tp >= ref:
                    return False, f"做空的止盈 {tp} 必须低于{'限价' if is_limit else '当前价'} {ref}"

            notional = qty * ref
            max_notional = self.max_leverage * self.equity(close)
            if notional > max_notional + 1e-9:
                return False, (f"名义金额 ${notional:,.2f}（{qty} 股 × {ref}）超过购买力上限 "
                               f"${max_notional:,.2f}（{self.max_leverage:g} × 权益）")

            oid = self.next_id
            self.next_id += 1
            self.pending = {
                "id": oid, "type": "limit" if is_limit else "market", "side": side, "qty": qty,
                "limit_price": limit_price, "stop_loss": sl, "take_profit": tp,
                "placed_time": bar["time"], "placed_idx": i,
            }
            if is_limit:
                msg = (f"已挂限价单#{oid}：{kind_cn} {qty} 股 @ {limit_price}，"
                       f"止损 {sl if sl is not None else '无'}，止盈 {tp if tp is not None else '无'}，收盘前有效")
            else:
                msg = (f"已接受市价单#{oid}：下一根 K 线开盘{kind_cn} {qty} 股，"
                       f"止损 {sl if sl is not None else '无'}，止盈 {tp if tp is not None else '无'}")
            return True, msg

        if action == "close":
            if self.pos is None:
                return False, "当前空仓，无需 close"
            if self.pending is not None:
                return False, f"已有挂单#{self.pending['id']}，请先 cancel"
            oid = self.next_id
            self.next_id += 1
            self.pending = {"id": oid, "type": "close", "placed_time": bar["time"], "placed_idx": i}
            return True, f"已提交平仓指令#{oid}：下一根 K 线开盘平掉全部持仓"

        if action == "modify":
            if self.pos is None:
                return False, "当前空仓，无法 modify"
            if "stop_loss" not in dec and "take_profit" not in dec:
                return False, "modify 需要给出 stop_loss 和/或 take_profit（null 表示取消）"
            pos = self.pos
            side = pos["side"]
            if "stop_loss" in dec:
                sl = _as_number(dec.get("stop_loss"))
                if sl is _INVALID:
                    return False, "stop_loss 必须是数字或 null"
                if sl is not None:
                    if sl <= 0:
                        return False, "stop_loss 必须为正数"
                    if side > 0 and sl >= close:
                        return False, f"多头止损 {sl} 必须低于当前价 {close}"
                    if side < 0 and sl <= close:
                        return False, f"空头止损 {sl} 必须高于当前价 {close}"
                pos["stop_loss"] = sl
            if "take_profit" in dec:
                tp = _as_number(dec.get("take_profit"))
                if tp is _INVALID:
                    return False, "take_profit 必须是数字或 null"
                if tp is not None:
                    if tp <= 0:
                        return False, "take_profit 必须为正数"
                    if side > 0 and tp <= close:
                        return False, f"多头止盈 {tp} 必须高于当前价 {close}"
                    if side < 0 and tp >= close:
                        return False, f"空头止盈 {tp} 必须低于当前价 {close}"
                pos["take_profit"] = tp
            sl, tp = pos["stop_loss"], pos["take_profit"]
            return True, (f"已修改保护单：止损 {sl if sl is not None else '无'}，"
                          f"止盈 {tp if tp is not None else '无'}（下一根 K 线起生效）")

        if action == "cancel":
            if self.pending is None or self.pending["type"] != "limit":
                return False, "当前没有未成交的限价单可撤"
            oid = dec.get("order_id")
            if isinstance(oid, str) and oid.strip().lower() == "all":
                pass
            else:
                oid_num = _as_number(oid)
                if oid_num is _INVALID or oid_num is None or int(oid_num) != self.pending["id"]:
                    return False, f"当前挂单是#{self.pending['id']}，请用对应 order_id 或 \"all\""
            cid = self.pending["id"]
            self.pending = None
            return True, f"已撤销限价单#{cid}"

        return False, f"未知 action: {action!r}"

    # ---- 收盘处理 ----
    def settle_at_close(self, i, bar):
        self.events = []
        if self.pending is not None:
            pid = self.pending["id"]
            self.pending = None
            self.events.append(f"未成交挂单#{pid} 收盘自动撤销")
        if self.pos is not None:
            px = round(bar["close"] - self.pos["side"] * self.slippage, 3)
            self._close_position(px, bar, i, "eod")
        return self.events
