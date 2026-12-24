# -*- coding: utf-8 -*-
"""v2 Exchange 订单系统单元测试：python -m unittest discover -s tests -v"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim.exchange import Exchange  # noqa: E402

T = ["09:30", "09:33", "09:36", "09:39", "09:42", "09:45", "09:48"]


def mk(o, h, l, c, n=None, times=None):
    times = times or T
    return [{
        "et": f"2023-12-01T{t}:00-05:00", "date": "2023-12-01", "time": t,
        "open": o[k], "high": h[k], "low": l[k], "close": c[k], "volume": 1000, "turnover": 1000 * c[k],
    } for k, t in enumerate(times[:n] if n else times)]


FLAT = mk([100] * 7, [101] * 7, [99] * 7, [100] * 7)


class TestExchange(unittest.TestCase):
    def setUp(self):
        self.bars = FLAT
        self.ex = Exchange(self.bars, capital=10000)

    def run_to(self, i, override=None):
        """依次推进 bar 0..i；override = {idx: {o,h,l,c}} 覆盖指定 bar。"""
        override = override or {}
        for k in range(i + 1):
            b = dict(self.bars[k])
            b.update(override.get(k, {}))
            self.ex.process_bar(k, b)
        return dict(self.bars[i], **override.get(i, {}))

    # ---------- 市价 + 括号保护单 + 止损(OCO) ----------
    def test_market_buy_bracket_oco_stop(self):
        ex = self.ex
        ok, msg, oid = ex.place_order("buy", "market", 10, stop_loss=95, take_profit=105, reason="t", bar=self.bars[0], i=0)
        self.assertTrue(ok, msg)
        self.assertIsNone(ex.pos)  # 下一根才成交
        self.run_to(1)
        self.assertEqual(ex.pos["qty"], 10)
        self.assertEqual(ex.pos["avg_price"], 100.01)  # 开盘 100 + 0.01 滑点
        ws = ex.working_orders()
        self.assertEqual(len(ws), 2)
        sl = [o for o in ws if o["role"] == "stop_loss"][0]
        tp = [o for o in ws if o["role"] == "take_profit"][0]
        self.assertEqual((sl["type"], sl["side"], sl["price"], sl["reduce_only"]), ("stop", -1, 95.0, True))
        self.assertEqual((tp["type"], tp["side"], tp["price"], tp["reduce_only"]), ("limit", -1, 105.0, True))
        self.assertEqual(sl["oco_group"], tp["oco_group"])
        # bar1（成交当根）即使 low 跌破 95 也不触发
        ex2 = Exchange(FLAT)
        ex2.place_order("buy", "market", 10, stop_loss=95, bar=FLAT[0], i=0)
        b1 = dict(FLAT[1], low=90)
        ex2.process_bar(1, b1)
        self.assertIsNotNone(ex2.pos)
        # bar2 跌破 95 → 止损成交 min(open, 95) - 0.01 = 94.99；止盈腿被 OCO 撤销
        b2 = dict(FLAT[2], low=94)
        ex.process_bar(2, b2)
        self.assertIsNone(ex.pos)
        self.assertEqual(len(ex.trades), 1)
        tr = ex.trades[0]
        self.assertEqual(tr["exit_reason"], "stop_loss")
        self.assertEqual(tr["exit_price"], 94.99)
        self.assertEqual(tr["stop_loss"], 95.0)
        self.assertEqual(tr["take_profit"], 105.0)
        self.assertAlmostEqual(tr["fees"], 2.0)
        self.assertAlmostEqual(tr["net_pnl"], round((94.99 - 100.01) * 10 - 2.0, 2))
        self.assertEqual(tp["status"], "cancelled")
        self.assertEqual(sl["status"], "filled")

    def test_take_profit_gap_and_stop_priority(self):
        ex = self.ex
        ex.place_order("buy", "market", 10, stop_loss=95, take_profit=105, bar=FLAT[0], i=0)
        self.run_to(1)
        # bar2 同时触及 95 和 105 → 止损优先
        ex.process_bar(2, dict(FLAT[2], high=106, low=94))
        self.assertEqual(ex.trades[-1]["exit_reason"], "stop_loss")
        # 新开一笔，止盈正常触发（开 100 < 105 → 按 105 成交）
        ex.place_order("buy", "market", 10, stop_loss=95, take_profit=105, bar=FLAT[3], i=3)
        self.run_to(4)
        ex.process_bar(5, dict(FLAT[5], high=106))
        self.assertEqual(ex.trades[-1]["exit_reason"], "take_profit")
        self.assertEqual(ex.trades[-1]["exit_price"], 105.0)
        self.assertAlmostEqual(ex.trades[-1]["net_pnl"], round((105 - 100.01) * 10 - 2.0, 2))

    # ---------- 限价 / 止损 挂单 ----------
    def test_limit_entry_gap_improvement_and_modify_cancel(self):
        ex = self.ex
        ok, _, oid = ex.place_order("buy", "limit", 10, price=98.0, bar=FLAT[0], i=0)
        self.assertTrue(ok)
        self.run_to(1)
        self.assertIsNone(ex.pos)  # low 99 > 98 未成交
        ok, msg = ex.modify_order(oid, price=99.5, qty=20, bar=FLAT[1], i=1)
        self.assertTrue(ok, msg)
        self.assertEqual((ex.orders[oid]["price"], ex.orders[oid]["qty"]), (99.5, 20))
        # bar2 low 99 → min(99.5, open=100)=99.5 成交 20 股
        ex.process_bar(2, dict(FLAT[2], low=99.0))
        self.assertEqual(ex.pos["qty"], 20)
        self.assertEqual(ex.pos["avg_price"], 99.5)
        # 另一笔：开盘跳空低于限价 → 按开盘价（更优）成交
        ex2 = Exchange(FLAT)
        ex2.place_order("buy", "limit", 10, price=98.0, bar=FLAT[0], i=0)
        ex2.process_bar(1, dict(FLAT[1], open=96.0, low=95.0))
        self.assertEqual(ex2.pos["avg_price"], 96.0)

    def test_cancel_and_cancel_all(self):
        ex = self.ex
        _, _, a = ex.place_order("buy", "limit", 10, price=95, bar=FLAT[0], i=0)
        _, _, b = ex.place_order("sell", "stop", 10, price=103, bar=FLAT[0], i=0)
        ok, msg = ex.cancel_order(a)
        self.assertTrue(ok)
        self.assertEqual(ex.orders[a]["status"], "cancelled")
        ok, msg = ex.cancel_order(a)  # 已撤不能再撤
        self.assertFalse(ok)
        ok, msg = ex.modify_order(a, price=90)
        self.assertFalse(ok)  # 已撤不能改
        ok, msg = ex.cancel_all()
        self.assertTrue(ok)
        self.assertEqual(ex.orders[b]["status"], "cancelled")
        ok, msg = ex.cancel_all()
        self.assertTrue(ok)

    def test_stop_entry_breakout_and_stop_sell_gap(self):
        ex = self.ex
        ok, _, oid = ex.place_order("buy", "stop", 10, price=102.0, bar=FLAT[0], i=0)
        self.assertTrue(ok)
        self.run_to(1)
        self.assertIsNone(ex.pos)
        ex.process_bar(2, dict(FLAT[2], open=101.0, high=103.0))  # max(101,102)+0.01
        self.assertEqual(ex.pos["avg_price"], 102.01)
        # 跳空低开穿越止损：open 93 -> 92.99
        ex.place_order("sell", "stop", 10, price=95.0, reduce_only=True, bar=FLAT[3], i=3)
        self.run_to(4)
        ex.process_bar(5, dict(FLAT[5], open=93.0, low=92.0))
        self.assertIsNone(ex.pos)
        self.assertEqual(ex.trades[-1]["exit_reason"], "stop_loss")
        self.assertEqual(ex.trades[-1]["exit_price"], 92.99)

    # ---------- 加减仓 / 部分平仓 / 反手 ----------
    def test_scale_out_and_partial_close(self):
        ex = self.ex
        ex.place_order("buy", "market", 100, bar=FLAT[0], i=0)   # 100.01
        self.run_to(1)
        ok, _ = ex.close_position(qty=40, bar=FLAT[1], i=1)
        self.assertTrue(ok)
        ex.process_bar(2, FLAT[2])  # 开盘 100 → 卖 99.99
        self.assertEqual(ex.pos["qty"], 60)
        tr = ex.trades[-1]
        self.assertEqual((tr["qty"], tr["side"], tr["exit_reason"]), (40, "long", "manual"))
        self.assertEqual(tr["exit_price"], 99.99)
        self.assertAlmostEqual(tr["fees"], round(0.01 * 40 + 1.0, 2))  # 入场费分摊 0.4 + 本次 1.0
        self.assertAlmostEqual(tr["net_pnl"], round((99.99 - 100.01) * 40 - 1.4, 2))
        # 剩余 60 股挂止盈减仓 20 股 @ 103
        ok, _, _ = ex.place_order("sell", "limit", 20, price=103.0, reduce_only=True, bar=FLAT[2], i=2)
        self.assertTrue(ok)
        self.run_to(3)
        ex.process_bar(4, dict(FLAT[4], high=104.0))
        self.assertEqual(ex.pos["qty"], 40)
        self.assertEqual(ex.trades[-1]["exit_reason"], "manual")
        self.assertEqual(ex.trades[-1]["exit_price"], 103.0)

    def test_trade_records_initial_sl_tp_at_entry(self):
        ex = self.ex
        ex.place_order("buy", "market", 10, stop_loss=95.0, take_profit=105.0, bar=FLAT[0], i=0)
        self.run_to(1)  # 成交，生成 OCO：#2 止损 95 / #3 止盈 105
        self.assertEqual((ex.pos["init_sl"], ex.pos["init_tp"]), (95.0, 105.0))
        sl = [o for o in ex.working_orders() if o["role"] == "stop_loss"][0]
        tp = [o for o in ex.working_orders() if o["role"] == "take_profit"][0]
        ex.modify_order(sl["id"], price=97.0)   # 之后移动止损
        ex.modify_order(tp["id"], price=104.0)  # 之后移动止盈
        ex.process_bar(2, dict(FLAT[2], low=96.0))  # 触发移动后的止损 97
        tr = ex.trades[-1]
        self.assertEqual(tr["exit_reason"], "stop_loss")
        self.assertEqual(tr["exit_price"], 96.99)
        self.assertEqual(tr["stop_loss"], 97.0)             # 出场时的止损
        self.assertEqual(tr["init_stop_loss"], 95.0)        # 开仓时的止损（用于画盈亏比矩形）
        self.assertEqual(tr["init_take_profit"], 105.0)     # 开仓时的止盈

    def test_add_and_flip(self):
        ex = self.ex
        ex.place_order("buy", "market", 10, bar=FLAT[0], i=0)  # 100.01
        self.run_to(1)
        ex.place_order("buy", "market", 10, bar=FLAT[1], i=1)
        ex.process_bar(2, dict(FLAT[2], open=102.0))  # 102.01
        self.assertEqual(ex.pos["qty"], 20)
        self.assertAlmostEqual(ex.pos["avg_price"], round((100.01 + 102.01) / 2, 4))
        # 反手：卖 50 @ 下一根开盘 100 - 0.01 = 99.99 → 平掉 20 多单，开 30 空单
        ex.place_order("sell", "market", 50, bar=FLAT[2], i=2)
        ex.process_bar(3, dict(FLAT[3], open=100.0))
        self.assertEqual(ex.pos["side"], -1)
        self.assertEqual(ex.pos["qty"], 30)
        self.assertEqual(ex.pos["avg_price"], 99.99)
        self.assertEqual(len(ex.trades), 1)
        self.assertEqual(ex.trades[0]["qty"], 20)
        self.assertEqual(ex.trades[0]["side"], "long")

    def test_short_with_stop_oco_and_buyback(self):
        ex = self.ex
        ex.place_order("sell", "market", 10, stop_loss=104, take_profit=96, bar=FLAT[0], i=0)
        self.run_to(1)
        self.assertEqual(ex.pos["side"], -1)
        self.assertEqual(ex.pos["avg_price"], 99.99)
        ws = ex.working_orders(reduce_only=True)
        self.assertEqual({o["role"] for o in ws}, {"stop_loss", "take_profit"})
        sl = [o for o in ws if o["role"] == "stop_loss"][0]
        self.assertEqual((sl["type"], sl["side"], sl["price"]), ("stop", 1, 104.0))
        ex.process_bar(2, dict(FLAT[2], high=105))  # max(open=100,104)+0.01
        self.assertIsNone(ex.pos)
        tr = ex.trades[-1]
        self.assertEqual((tr["exit_reason"], tr["exit_price"], tr["side"]), ("stop_loss", 104.01, "short"))
        self.assertAlmostEqual(tr["net_pnl"], round((99.99 - 104.01) * 10 - 2.0, 2))

    # ---------- 校验 / 拒绝 ----------
    def test_rejections(self):
        ex = self.ex
        b = FLAT[0]
        bad = [
            dict(side="buy", order_type="market", qty=0),
            dict(side="hold", order_type="market", qty=10),
            dict(side="buy", order_type="limit", qty=10),               # 缺 price
            dict(side="buy", order_type="market", qty=300),             # 30000 > 20000 购买力
            dict(side="buy", order_type="market", qty=10, stop_loss=101),
            dict(side="buy", order_type="market", qty=10, take_profit=99),
            dict(side="sell", order_type="market", qty=10, stop_loss=99),
            dict(side="buy", order_type="market", qty=10, reduce_only=True),  # 空仓
        ]
        for kw in bad:
            ok, msg, _ = ex.place_order(bar=b, i=0, **kw)
            self.assertFalse(ok, f"应被拒绝: {kw} -> {msg}")
        self.assertEqual(len(ex.orders), 0)
        ex.place_order("buy", "market", 10, bar=b, i=0)
        self.run_to(1)
        # 持仓中：reduce_only 方向错误 / 数量超持仓
        self.assertFalse(ex.place_order("buy", "limit", 10, price=95, reduce_only=True, bar=FLAT[1], i=1)[0])
        self.assertFalse(ex.place_order("sell", "limit", 11, price=105, reduce_only=True, bar=FLAT[1], i=1)[0])
        # 空仓 close 失败
        ex2 = Exchange(FLAT)
        ok, _ = ex2.close_position(bar=FLAT[0], i=0)
        self.assertFalse(ok)
        # 已有持仓时再买使净头寸超购买力
        ok, msg, _ = ex.place_order("buy", "market", 150, bar=FLAT[1], i=1)  # (10+150)*100=16000 <= 20000 ok
        self.assertTrue(ok, msg)
        ok, msg, _ = ex.place_order("buy", "market", 60, bar=FLAT[1], i=1)   # 220*100 > 20000
        self.assertFalse(ok)

    # ---------- 收盘 ----------
    def test_settle_at_close(self):
        ex = self.ex
        ex.place_order("buy", "market", 10, bar=FLAT[0], i=0)
        self.run_to(1)
        ex.place_order("buy", "limit", 10, price=90, bar=FLAT[1], i=1)      # 不会成交的挂单
        ex.place_order("sell", "limit", 5, price=120, reduce_only=True, bar=FLAT[1], i=1)  # 不会成交的止盈减仓
        last = dict(FLAT[6], close=101.0)
        for k in range(2, 6):
            ex.process_bar(k, FLAT[k])
        ex.process_bar(6, last)
        ev = ex.settle_at_close(6, last)
        self.assertTrue(any("强平" in e or "平仓" in e for e in ev + ex.events) or len(ex.trades) == 1)
        self.assertIsNone(ex.pos)
        self.assertEqual(ex.trades[-1]["exit_reason"], "eod")
        self.assertEqual(ex.trades[-1]["exit_price"], 100.99)  # close 101 - 0.01
        self.assertEqual(ex.working_orders(), [])

    def test_account_oco_and_buying_power(self):
        ex = self.ex
        ex.place_order("buy", "market", 10, stop_loss=95, take_profit=105, bar=FLAT[0], i=0)
        ex.process_bar(1, FLAT[1])
        ex.place_order("buy", "limit", 5, price=99, bar=FLAT[1], i=1)
        text = ex.describe_account(100)
        self.assertIn("在途挂单 $495.00", text)
        self.assertIn("剩余 $18,502.80", text)
        self.assertEqual(text.count("OCO 组 1"), 2)
        self.assertTrue(ex.cancel_order(2)[0])
        self.assertEqual(ex.orders[3]["status"], "cancelled")
        self.assertEqual(ex.orders[4]["status"], "working")

    def test_old_bracket_cannot_close_reopened_position(self):
        ex = self.ex
        ex.place_order("buy", "market", 5, stop_loss=95, take_profit=110, bar=FLAT[0], i=0)
        ex.process_bar(1, FLAT[1])
        ex.close_position(bar=FLAT[1], i=1)
        ex.process_bar(2, FLAT[2])
        self.assertFalse(ex.working_orders())
        self.assertEqual({n["order_id"] for n in ex.notices if n["kind"]=="cancelled"}, {2, 3})
        ex.place_order("buy", "market", 5, bar=FLAT[2], i=2)
        ex.process_bar(3, FLAT[3])
        ex.process_bar(4, dict(FLAT[4], low=94))
        self.assertEqual(ex.signed_qty(), 5)
        self.assertEqual(len(ex.trades), 1)

    def test_flip_protects_only_new_position(self):
        ex = self.ex
        ex.place_order("buy", "market", 5, stop_loss=95, take_profit=110, bar=FLAT[0], i=0)
        ex.process_bar(1, FLAT[1])
        ex.place_order("sell", "market", 8, stop_loss=104, take_profit=94, bar=FLAT[1], i=1)
        ex.close_position(bar=FLAT[1], i=1)
        ex.process_bar(2, FLAT[2])
        self.assertEqual(ex.signed_qty(), -3)
        self.assertEqual([(o["side"], o["qty"]) for o in ex.working_orders()], [(1, 3), (1, 3)])
        self.assertEqual(ex.orders[5]["cancel_reason"], "原持仓已平")

    def test_modify_entry_attached_protection(self):
        ex = self.ex
        ex.place_order("buy", "limit", 10, price=95, stop_loss=90, take_profit=105, bar=FLAT[0], i=0)
        ok, msg = ex.modify_order(1, price=96, stop_loss=92, take_profit=104, bar=FLAT[1], i=1)
        self.assertTrue(ok, msg)
        o = ex.orders[1]
        self.assertEqual((o["price"], o["attach_sl"], o["attach_tp"]), (96.0, 92.0, 104.0))
        self.assertIn("附带止损 92.0", msg)
        ok, msg = ex.modify_order(1, stop_loss=97)  # 做多止损不得高于限价，且失败时不应改动已有字段
        self.assertFalse(ok)
        self.assertEqual((ex.orders[1]["price"], ex.orders[1]["attach_sl"]), (96.0, 92.0))
        ex.process_bar(2, dict(FLAT[2], low=95))
        self.assertEqual(ex.pos["avg_price"], 96.0)
        self.assertEqual({o["role"]: o["price"] for o in ex.working_orders(reduce_only=True)},
                         {"stop_loss": 92.0, "take_profit": 104.0})
        ok, msg = ex.modify_order(3, stop_loss=91)  # reduce_only 保护单不走附带参数
        self.assertFalse(ok)
        self.assertIn("reduce_only", msg)

    def test_describe_account(self):
        ex = self.ex
        ex.place_order("buy", "limit", 10, price=95, bar=FLAT[0], i=0)
        txt = ex.describe_account(100.0)
        self.assertIn("权益 $10,000.00", txt)
        self.assertIn("持仓：无", txt)
        self.assertIn("#1 限价买入 10 股 @ 95.0", txt)


if __name__ == "__main__":
    unittest.main()
