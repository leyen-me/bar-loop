# -*- coding: utf-8 -*-
"""v2 模拟交易所：完整订单系统，供 tool-call agent 自主控制仓位与订单。

支持：
- 市价单 / 限价单 / 止损单（stop：价格触及后按市价成交），可开仓、加仓、减仓、平仓、反手（净头寸制）
- reduce_only 订单（只减仓）：止损、止盈、部分止盈、手动平仓
- 挂单可改价 / 改量 / 撤销；attach 在入场单上的 stop_loss / take_profit 在成交后自动变为 OCO 保护单
- 同日有效：收盘撤销所有未成交挂单并强平持仓

撮合时序（第 i 根 bar）：
  1. 上一根及更早提交的市价单按开盘价 ± 滑点成交
  2. reduce_only 止损单（stop）触发 → 按不利滑点成交
  3. reduce_only 限价单（止盈）触发 → 按限价成交（跳空穿越按开盘价，更优）
  4. 其余挂单（入场限价单 / 入场止损单）触发成交，成交后生成 OCO 保护单（下一根起生效）
  同一根内先止损后止盈；当根提交的单最早下一根生效；任何 order 的 created_idx == i 都不会在 bar i 触发。
"""
import math

REASON_LABELS = {"manual": "手动平仓", "stop_loss": "止损", "take_profit": "止盈", "eod": "收盘强平"}


class Exchange:
    def __init__(self, bars, capital=10000.0, slippage=0.01, commission_per_share=0.005,
                 commission_min=1.0, max_leverage=2.0):
        self.bars = bars
        self.capital = float(capital)
        self.cash = float(capital)
        self.slippage = slippage
        self.commission_per_share = commission_per_share
        self.commission_min = commission_min
        self.max_leverage = max_leverage

        self.pos = None      # {side, qty, avg_price, opened_time, opened_idx, entry_fee_per_share}
        self.orders = {}     # id -> order dict
        self.next_id = 1
        self.trades = []     # 每笔平仓（减仓）记录
        self.realized = 0.0
        self.total_fees = 0.0
        self.events = []    # 当前 bar 的事件文本（给日志/展示）
        self.notices = []   # 当前 bar 的结构化事件（给 agent 的“被动成交通知”）

    # ------------------------------------------------------------------ 账户
    def signed_qty(self):
        return 0 if self.pos is None else self.pos["side"] * self.pos["qty"]

    def equity(self, price):
        return self.cash + self.signed_qty() * price

    def _fee(self, qty):
        return round(max(self.commission_min, self.commission_per_share * qty), 2)

    def working_orders(self, reduce_only=None):
        out = [o for o in self.orders.values() if o["status"] == "working"]
        if reduce_only is not None:
            out = [o for o in out if o["reduce_only"] == reduce_only]
        return sorted(out, key=lambda o: o["id"])

    def _new_order(self, **kw):
        oid = self.next_id
        self.next_id += 1
        o = {
            "id": oid, "type": None, "side": 1, "qty": 0, "price": None, "reduce_only": False,
            "status": "working", "role": "entry", "oco_group": None, "attach_sl": None, "attach_tp": None,
            "reason": "", "created_idx": None, "created_time": None,
            "filled_idx": None, "filled_time": None, "filled_price": None, "filled_qty": None,
            "fee": 0.0, "cancel_reason": None,
        }
        o.update(kw)
        self.orders[oid] = o
        return o

    @staticmethod
    def _ord_label(o):
        side = "买入" if o["side"] > 0 else "卖出"
        t = {"market": "市价", "limit": "限价", "stop": "止损/触发"}[o["type"]]
        ro = "（只减仓）" if o["reduce_only"] else ""
        px = f" @ {o['price']}" if o["price"] is not None else ""
        return f"{t}{side}{ro} {o['qty']} 股{px}"

    # ------------------------------------------------------------------ 成交核心
    def _current_sl_tp(self, exclude_id=None):
        sl = tp = None
        for o in self.working_orders(reduce_only=True):
            if o["id"] == exclude_id:
                continue
            if o["role"] == "stop_loss" and o["type"] == "stop":
                sl = o["price"]
            elif o["role"] == "take_profit" and o["type"] == "limit":
                tp = o["price"]
        return sl, tp

    @staticmethod
    def _exit_reason(order):
        if order["role"] in ("stop_loss", "take_profit", "eod"):
            return order["role"]
        return "manual"

    def _open_new(self, side, qty, price, bar, i, fee, qty_for_fee, init_sl=None, init_tp=None):
        self.pos = {
            "side": side, "qty": qty, "avg_price": round(price, 4),
            "opened_time": bar["time"], "opened_idx": i,
            "entry_fee_per_share": fee / qty_for_fee if qty_for_fee else 0.0,
            # 开仓时的初始止盈/止损（用于画盈亏比矩形；之后移动止损不影响这里的记录）
            "init_sl": init_sl, "init_tp": init_tp,
        }

    def _fill_order(self, order, price, bar, i):
        side, qty = order["side"], order["qty"]
        ev, notes = [], []

        def add(msg, kind, **kw):
            ev.append(msg)
            notes.append({"kind": kind, "text": msg, **kw})

        if order["reduce_only"]:
            if self.pos is None or self.pos["side"] == side:
                order["status"] = "cancelled"
                order["cancel_reason"] = "reduce_only 订单无仓位可减"
                add(f"订单#{order['id']} 撤销（reduce_only 无仓位可减）", "cancelled", order_id=order["id"])
                self.notices += notes
                return ev
            if self.pos["qty"] < qty:
                qty = self.pos["qty"]
        fee = self._fee(qty)
        if side > 0:
            self.cash -= qty * price + fee
        else:
            self.cash += qty * price - fee
        self.total_fees += fee
        order.update({"status": "filled", "filled_price": price, "filled_time": bar["time"],
                      "filled_idx": i, "filled_qty": qty, "fee": fee})
        add(f"✅ 订单#{order['id']} 成交：{self._ord_label(order)} → {qty} 股 @ {price:.3f}，手续费 ${fee:.2f}",
            "fill", order_id=order["id"], order_type=order["type"], side=side, qty=qty, price=price,
            reduce_only=order["reduce_only"], role=order["role"], exit_reason=None, net_pnl=None)

        dq = side * qty
        # 开仓时的初始保护位：优先用入场单附带的 attach_sl/tp；没有则用当时已挂着的保护单
        prior_side = self.pos["side"] if self.pos else None
        opened_qty = qty
        if self.pos is None:
            cur_sl, cur_tp = self._current_sl_tp(exclude_id=order["id"])
            init_sl = order["attach_sl"] if order["attach_sl"] is not None else cur_sl
            init_tp = order["attach_tp"] if order["attach_tp"] is not None else cur_tp
            self._open_new(side, qty, price, bar, i, fee, qty, init_sl=init_sl, init_tp=init_tp)
        else:
            q = self.pos["side"] * self.pos["qty"]
            if (q > 0) == (dq > 0):  # 同向加仓
                old_qty, old_avg, old_eps = self.pos["qty"], self.pos["avg_price"], self.pos["entry_fee_per_share"]
                new_qty = old_qty + qty
                self.pos["avg_price"] = round((old_qty * old_avg + qty * price) / new_qty, 4)
                self.pos["qty"] = new_qty
                self.pos["entry_fee_per_share"] = (old_eps * old_qty + fee) / new_qty
            else:  # 反向：先平仓，剩余反手
                old_side = self.pos["side"]
                old_avg = self.pos["avg_price"]
                closing = min(self.pos["qty"], qty)
                eps = self.pos["entry_fee_per_share"]
                sl, tp = self._current_sl_tp(exclude_id=order["id"])
                if order["role"] == "stop_loss":
                    sl = order["price"]
                if order["role"] == "take_profit":
                    tp = order["price"]
                gross = (price - old_avg) * closing * old_side
                entry_fee_alloc = eps * closing
                exit_fee_alloc = fee * closing / qty
                fees = entry_fee_alloc + exit_fee_alloc
                net = gross - fees
                self.realized += net
                ocs = "manual"
                for o in self.working_orders():
                    if o["id"] != order["id"] and o["oco_group"] is not None and o["side"] == -old_side:
                        ocs = o["oco_group"]
                        break
                self.trades.append({
                    "no": len(self.trades) + 1, "side": "long" if old_side > 0 else "short",
                    "qty": closing, "entry_time": self.pos["opened_time"], "entry_price": round(old_avg, 3),
                    "exit_time": bar["time"], "exit_price": round(price, 3),
                    "exit_reason": self._exit_reason(order), "stop_loss": sl, "take_profit": tp,
                    "init_stop_loss": self.pos.get("init_sl"), "init_take_profit": self.pos.get("init_tp"),
                    "gross_pnl": round(gross, 2), "fees": round(fees, 2), "net_pnl": round(net, 2),
                })
                add(f"   平仓明细：{'多' if old_side > 0 else '空'} {closing} 股，"
                    f"开仓价 {old_avg:.3f} → {price:.3f}，本笔净盈亏 ${net:+.2f}（{REASON_LABELS[self._exit_reason(order)]}）",
                    "close", side=old_side, qty=closing, entry_price=round(old_avg, 3), exit_price=round(price, 3),
                    exit_reason=self._exit_reason(order), net_pnl=round(net, 2), order_id=order["id"])
                # 已成交订单的平仓信息挂到同一次成交的 notice 上，方便前端/通知着色
                for _n in reversed(notes):
                    if _n["kind"] == "fill":
                        _n["exit_reason"] = self._exit_reason(order)
                        _n["net_pnl"] = round(net, 2)
                        _n["closed_side"] = old_side
                        _n["closed_qty"] = closing
                        break
                opened_qty = qty - closing
                remaining_pos = self.pos["qty"] - closing
                if qty > closing:  # 反手开新仓
                    rem = qty - closing
                    init_sl = order["attach_sl"] if order["attach_sl"] is not None else None
                    init_tp = order["attach_tp"] if order["attach_tp"] is not None else None
                    self._open_new(side, rem, price, bar, i, fee * rem / qty, rem, init_sl=init_sl, init_tp=init_tp)
                elif remaining_pos > 0:
                    self.pos["qty"] = remaining_pos
                else:
                    self.pos = None

        # OCO：同组其他挂单撤销
        if order["oco_group"] is not None:
            for o in self.working_orders():
                if o["id"] != order["id"] and o["oco_group"] == order["oco_group"]:
                    o["status"] = "cancelled"
                    o["cancel_reason"] = "OCO 同组订单已成交"
                    add(f"   OCO：订单#{o['id']} 自动撤销", "oco_cancel", order_id=o["id"])

        if prior_side is not None and (self.pos is None or self.pos["side"] != prior_side):
            for old in self.working_orders(reduce_only=True):
                old["status"] = "cancelled"
                old["cancel_reason"] = "原持仓已平"
                add(f"   原持仓已平，撤销只减仓订单#{old['id']}", "cancelled", order_id=old["id"])

        # 入场单成交后生成保护单（下一根起生效）
        if opened_qty and order["role"] == "entry" and (order["attach_sl"] is not None or order["attach_tp"] is not None):
            gid = order["id"]
            kids = []
            if order["attach_sl"] is not None:
                c = self._new_order(type="stop", side=-side, qty=opened_qty, price=order["attach_sl"], reduce_only=True,
                                    role="stop_loss", oco_group=gid, reason="入场附带止损", created_idx=i,
                                    created_time=bar["time"])
                kids.append(f"#{c['id']} 止损 {c['price']}")
            if order["attach_tp"] is not None:
                c = self._new_order(type="limit", side=-side, qty=opened_qty, price=order["attach_tp"], reduce_only=True,
                                    role="take_profit", oco_group=gid, reason="入场附带止盈", created_idx=i,
                                    created_time=bar["time"])
                kids.append(f"#{c['id']} 止盈 {c['price']}")
            if kids:
                add(f"   已为订单#{order['id']} 生成 OCO 保护单：" + " / ".join(kids), "attached", order_id=order["id"])
        self.notices += notes
        return ev

    # ------------------------------------------------------------------ 逐 bar 撮合
    def process_bar(self, i, bar):
        self.events = []
        self.notices = []
        o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]
        due = [x for x in self.working_orders() if x["created_idx"] < i]

        # 1. 市价单按开盘成交
        for od in [x for x in due if x["type"] == "market"]:
            if od["status"] != "working":
                continue
            px = round(o + od["side"] * self.slippage, 3)
            self.events += self._fill_order(od, px, bar, i)
        # 2. reduce_only 止损单（stop）
        for od in [x for x in due if x["reduce_only"] and x["type"] == "stop"]:
            if od["status"] != "working":
                continue
            if od["side"] > 0 and h >= od["price"]:
                px = round(max(o, od["price"]) + self.slippage, 3)
            elif od["side"] < 0 and l <= od["price"]:
                px = round(min(o, od["price"]) - self.slippage, 3)
            else:
                continue
            self.events += self._fill_order(od, px, bar, i)
        # 3. reduce_only 限价单（止盈）
        for od in [x for x in due if x["reduce_only"] and x["type"] == "limit"]:
            if od["status"] != "working":
                continue
            if od["side"] > 0 and l <= od["price"]:
                px = round(min(od["price"], o), 3)
            elif od["side"] < 0 and h >= od["price"]:
                px = round(max(od["price"], o), 3)
            else:
                continue
            self.events += self._fill_order(od, px, bar, i)
        # 4. 入场挂单（非 reduce_only 的 stop / limit）
        for od in [x for x in due if not x["reduce_only"] and x["type"] in ("stop", "limit") and x["status"] == "working"]:
            if od["type"] == "stop":
                if od["side"] > 0 and h >= od["price"]:
                    px = round(max(o, od["price"]) + self.slippage, 3)
                elif od["side"] < 0 and l <= od["price"]:
                    px = round(min(o, od["price"]) - self.slippage, 3)
                else:
                    continue
            else:  # limit
                if od["side"] > 0 and l <= od["price"]:
                    px = round(min(od["price"], o), 3)
                elif od["side"] < 0 and h >= od["price"]:
                    px = round(max(od["price"], o), 3)
                else:
                    continue
            self.events += self._fill_order(od, px, bar, i)
        return self.events

    # ------------------------------------------------------------------ agent 可用操作
    def _pending_entry_notional(self, close, exclude_id=None):
        """其他尚未成交的开仓挂单（非 reduce_only）的名义金额合计（保守占用购买力）。"""
        return sum(o["qty"] * (o["price"] or close) for o in self.working_orders(reduce_only=False)
                   if o["id"] != exclude_id)

    def _check_entry_bp(self, new_qty_signed, ref_price, close, exclude_id=None):
        pending = self._pending_entry_notional(close, exclude_id)
        notional = abs(new_qty_signed) * ref_price + pending
        limit = self.max_leverage * self.equity(close)
        if notional > limit + 1e-9:
            avail = max(0.0, limit - pending - abs(self.signed_qty()) * close)
            hint = f"按现价约最多可新开 {int(avail // close)} 股" if ref_price else ""
            return (f"超出购买力：本单及在途开仓挂单合计名义金额 ${notional:,.2f}"
                    f"（成交后净头寸 {new_qty_signed:+d} 股，参考价 ${ref_price}），"
                    f"上限 ${limit:,.2f}（{self.max_leverage:g} × 权益）；"
                    f"剩余购买力约 ${avail:,.2f}，{hint}（可先 reduce_only 减仓、或改小 qty）")
        return None

    def place_order(self, side, order_type, qty, price=None, stop_loss=None, take_profit=None,
                    reduce_only=False, reason="", bar=None, i=None):
        """返回 (ok, message, order_id)。bar/i 为当前决策所在 bar。"""
        try:
            side_i = {"buy": 1, "sell": -1}[str(side).lower()]
        except KeyError:
            return False, f"side 必须是 buy 或 sell，收到 {side!r}", None
        if order_type not in ("market", "limit", "stop"):
            return False, f"order_type 必须是 market / limit / stop，收到 {order_type!r}", None
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            return False, f"qty 必须是正整数，收到 {qty!r}", None
        if qty <= 0 or qty != float(qty):
            return False, "qty 必须是正整数", None
        if order_type in ("limit", "stop"):
            try:
                price = float(price)
            except (TypeError, ValueError):
                return False, f"{order_type} 订单必须给出数字 price", None
            if not price or price <= 0:
                return False, "price 必须为正数", None
        else:
            price = None
        close = bar["close"]

        if reduce_only:
            if self.pos is None:
                return False, "当前空仓，不能下 reduce_only 订单", None
            if side_i == self.pos["side"]:
                return False, (f"当前持仓为{'多' if self.pos['side'] > 0 else '空'} {self.pos['qty']} 股，"
                               f"reduce_only 订单方向必须相反（用 {'sell' if self.pos['side'] > 0 else 'buy'}）"), None
            if qty > self.pos["qty"]:
                return False, f"reduce_only qty {qty} 超过当前持仓 {self.pos['qty']} 股", None
            role = "stop_loss" if order_type == "stop" else "manual"
            if stop_loss is not None or take_profit is not None:
                return False, "reduce_only 订单本身已是保护/平仓单，不能再附带 stop_loss/take_profit", None
            sl = tp = None
        else:
            role = "entry"
            try:
                sl = None if stop_loss in (None, "") else float(stop_loss)
                tp = None if take_profit in (None, "") else float(take_profit)
            except (TypeError, ValueError):
                return False, "stop_loss / take_profit 必须是数字或 null", None
            ref = price if price is not None else close
            if sl is not None:
                if sl <= 0:
                    return False, "stop_loss 必须为正数", None
                if side_i > 0 and sl >= ref:
                    return False, f"做多的 stop_loss {sl} 必须低于参考价 {ref}", None
                if side_i < 0 and sl <= ref:
                    return False, f"做空的 stop_loss {sl} 必须高于参考价 {ref}", None
            if tp is not None:
                if tp <= 0:
                    return False, "take_profit 必须为正数", None
                if side_i > 0 and tp <= ref:
                    return False, f"做多的 take_profit {tp} 必须高于参考价 {ref}", None
                if side_i < 0 and tp >= ref:
                    return False, f"做空的 take_profit {tp} 必须低于参考价 {ref}", None
            new_q = self.signed_qty() + side_i * qty
            err = self._check_entry_bp(new_q, ref, close)
            if err:
                return False, err, None

        o = self._new_order(type=order_type, side=side_i, qty=qty, price=price, reduce_only=bool(reduce_only),
                            role=role, reason=str(reason or ""),
                            attach_sl=(None if reduce_only else sl),
                            attach_tp=(None if reduce_only else tp),
                            created_idx=i, created_time=bar["time"])
        exec_txt = "下一根 K 线开盘成交" if order_type == "market" else "下一根 K 线起等待触发，收盘未成交自动撤销"
        extra = ""
        if not reduce_only and (o["attach_sl"] is not None or o["attach_tp"] is not None):
            extra = f"，附带止损 {o['attach_sl']} / 止盈 {o['attach_tp']}（成交后生成 OCO 保护单）"
        return True, f"已提交订单#{o['id']}：{self._ord_label(o)}{extra}；{exec_txt}", o["id"]

    def modify_order(self, order_id, price=None, qty=None, stop_loss=None, take_profit=None, bar=None, i=None):
        try:
            order_id = int(order_id)
        except (TypeError, ValueError):
            return False, f"order_id 必须是整数，收到 {order_id!r}"
        o = self.orders.get(order_id)
        if o is None:
            return False, f"订单#{order_id} 不存在"
        if o["status"] != "working":
            return False, f"订单#{order_id} 当前状态为 {o['status']}，不能修改"
        if o["type"] == "market":
            return False, f"订单#{order_id} 是市价单，下一根开盘直接成交，无法改价（可撤单后重下）"
        if o["reduce_only"] and (stop_loss is not None or take_profit is not None):
            return False, "reduce_only 挂单本身就是保护/平仓单，不支持 stop_loss / take_profit 参数（直接改 price）"
        changes = []
        new_price = o["price"]
        if price is not None:
            try:
                new_price = float(price)
            except (TypeError, ValueError):
                return False, "price 必须是数字"
            if new_price <= 0:
                return False, "price 必须为正数"
        new_qty = o["qty"]
        if qty is not None:
            try:
                new_qty = int(qty)
            except (TypeError, ValueError):
                return False, "qty 必须是正整数"
            if new_qty <= 0:
                return False, "qty 必须是正整数"
            if o["reduce_only"]:
                if self.pos is None or new_qty > self.pos["qty"]:
                    return False, f"reduce_only qty 不能超过当前持仓 {0 if self.pos is None else self.pos['qty']} 股"
        new_sl, new_tp = o.get("attach_sl"), o.get("attach_tp")
        if stop_loss is not None or take_profit is not None:
            ref = new_price if new_price is not None else o["price"]
            try:
                if stop_loss is not None:
                    new_sl = float(stop_loss)
                if take_profit is not None:
                    new_tp = float(take_profit)
            except (TypeError, ValueError):
                return False, "stop_loss / take_profit 必须是数字或 null"
            if stop_loss is not None:
                if new_sl <= 0:
                    return False, "stop_loss 必须为正数"
                if o["side"] > 0 and new_sl >= ref:
                    return False, f"做多的 stop_loss {new_sl} 必须低于参考价 {ref}"
                if o["side"] < 0 and new_sl <= ref:
                    return False, f"做空的 stop_loss {new_sl} 必须高于参考价 {ref}"
            if take_profit is not None:
                if new_tp <= 0:
                    return False, "take_profit 必须为正数"
                if o["side"] > 0 and new_tp <= ref:
                    return False, f"做多的 take_profit {new_tp} 必须高于参考价 {ref}"
                if o["side"] < 0 and new_tp >= ref:
                    return False, f"做空的 take_profit {new_tp} 必须低于参考价 {ref}"
        if price is None and qty is None and stop_loss is None and take_profit is None:
            return False, "modify_order 至少给出 price、qty、stop_loss 或 take_profit 之一"
        if not o["reduce_only"] and bar is not None:
            new_q = self.signed_qty() + o["side"] * new_qty
            err = self._check_entry_bp(new_q, new_price, bar["close"], exclude_id=o["id"])
            if err:
                return False, err
        if price is not None and new_price != o["price"]:
            o["price"] = new_price
            changes.append(f"价格 {new_price}")
        if qty is not None and new_qty != o["qty"]:
            o["qty"] = new_qty
            changes.append(f"数量 {new_qty}")
        if stop_loss is not None and new_sl != o.get("attach_sl"):
            o["attach_sl"] = new_sl
            changes.append(f"附带止损 {new_sl}")
        if take_profit is not None and new_tp != o.get("attach_tp"):
            o["attach_tp"] = new_tp
            changes.append(f"附带止盈 {new_tp}")
        if not changes:
            return True, f"订单#{order_id} 参数未变化"
        return True, f"已修改订单#{order_id}：{'，'.join(changes)}（{self._ord_label(o)}）"

    def cancel_order(self, order_id):
        try:
            order_id = int(order_id)
        except (TypeError, ValueError):
            return False, f"order_id 必须是整数，收到 {order_id!r}"
        o = self.orders.get(order_id)
        if o is None:
            return False, f"订单#{order_id} 不存在"
        if o["status"] != "working":
            return False, f"订单#{order_id} 当前状态为 {o['status']}，无法撤销"
        o["status"] = "cancelled"
        o["cancel_reason"] = "agent 撤单"
        msg = f"已撤销订单#{order_id}（{self._ord_label(o)}）"
        if o["oco_group"] is not None:
            for sib in self.working_orders():
                if sib["oco_group"] == o["oco_group"]:
                    sib["status"] = "cancelled"
                    sib["cancel_reason"] = "OCO 同组订单已撤销"
                    msg += f"；同组 OCO 订单#{sib['id']} 一并撤销"
        return True, msg

    def cancel_all(self):
        ws = self.working_orders()
        if not ws:
            return True, "当前没有挂单"
        ids = []
        for o in ws:
            if o["status"] == "working":
                o["status"] = "cancelled"
                o["cancel_reason"] = "agent 全部撤单"
                ids.append(o["id"])
        return True, "已撤销全部挂单：" + "、".join(f"#{x}" for x in ids)

    def close_position(self, qty=None, reason="", bar=None, i=None):
        if self.pos is None:
            return False, "当前空仓，无需平仓"
        pq = self.pos["qty"]
        if qty is None:
            q = pq
        else:
            try:
                q = int(qty)
            except (TypeError, ValueError):
                return False, "qty 必须是正整数"
            if q <= 0 or q > pq:
                return False, f"qty 必须在 1~{pq} 之间（当前持仓 {pq} 股）"
        side = -self.pos["side"]
        o = self._new_order(type="market", side=side, qty=q, reduce_only=True, role="manual",
                            reason=str(reason or ""), created_idx=i, created_time=bar["time"])
        return True, f"已提交市价平仓单#{o['id']}：{'卖出' if side < 0 else '买入'} {q} 股（只减仓），下一根 K 线开盘成交"

    # ------------------------------------------------------------------ 收盘
    def settle_at_close(self, i, bar):
        self.events = []
        self.notices = []
        for o in self.working_orders():
            o["status"] = "cancelled"
            o["cancel_reason"] = "收盘自动撤销"
            msg = f"收盘撤销挂单#{o['id']}（{self._ord_label(o)}）"
            self.events.append(msg)
            self.notices.append({"kind": "cancelled", "order_id": o["id"], "text": msg})
        if self.pos is not None:
            px = round(bar["close"] - self.pos["side"] * self.slippage, 3)
            o = self._new_order(type="market", side=-self.pos["side"], qty=self.pos["qty"], reduce_only=True,
                                role="eod", reason="收盘强平", created_idx=i, created_time=bar["time"])
            self.events += self._fill_order(o, px, bar, i)
        return self.events

    # ------------------------------------------------------------------ 给模型看的文本状态
    def describe_account(self, price):
        eq = self.equity(price)
        lines = [f"权益 ${eq:,.2f}（初始 ${self.capital:,.0f}，{(eq / self.capital - 1) * 100:+.2f}%）｜现金 ${self.cash:,.2f}｜"
                 f"已实现 ${self.realized:+,.2f}｜累计手续费 ${self.total_fees:,.2f}"]
        if self.pos is None:
            lines.append("持仓：无")
        else:
            p = self.pos
            upnl = (price - p["avg_price"]) * p["qty"] * p["side"]
            lines.append(f"持仓：{'多' if p['side'] > 0 else '空'} {p['qty']} 股 @ 均价 {p['avg_price']:.3f}"
                         f"（{p['opened_time']} 开仓，浮动盈亏 ${upnl:+,.2f}）")
        ws = self.working_orders()
        if not ws:
            lines.append("挂单：无")
        else:
            lines.append("挂单：")
            for o in ws:
                extra = []
                if o["oco_group"] is not None:
                    extra.append(f"OCO 组 {o['oco_group']}，撤一单即撤同组")
                if o["status"] == "working" and o["type"] == "market":
                    extra.append("下一根开盘成交")
                lines.append(f"  #{o['id']} {self._ord_label(o)}" + (f"（{'；'.join(extra)}）" if extra else ""))
        # 购买力（净头寸占用 + 在途开仓挂单占用，reduce_only 保护单不占额度）
        used_pos = abs(self.signed_qty()) * price
        used_pending = self._pending_entry_notional(price)
        limit = self.max_leverage * eq
        avail = max(0.0, limit - used_pos - used_pending)
        lines.append(
            f"购买力：上限 ${limit:,.2f}（{self.max_leverage:g}×权益）｜已占用 ${used_pos + used_pending:,.2f}"
            f"（净头寸 ${used_pos:,.2f} + 在途挂单 ${used_pending:,.2f}）｜剩余 ${avail:,.2f}（按现价约可新开 {int(avail // price) if price else 0} 股）"
        )
        if price:
            lines.append(
                f"仓位三档（占购买力上限，按现价）：30%≈{int(0.30 * limit // price)} 股｜"
                f"50%≈{int(0.50 * limit // price)} 股｜100%≈{int(limit // price)} 股；"
                f"按剩余购买力最多可新开 {int(avail // price)} 股（100% 档可用满剩余额度）"
            )
        return "\n".join(lines)
