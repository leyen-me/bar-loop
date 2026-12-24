# -*- coding: utf-8 -*-
"""PaperEnv 撮合规则单元测试：python -m unittest discover -s tests -v"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim.env import PaperEnv  # noqa: E402


def mk(times, o, h, l, c, v=1000):
    return [{
        "et": f"2023-12-01T{t}:00-05:00", "date": "2023-12-01", "time": t,
        "open": o[k], "high": h[k], "low": l[k], "close": c[k],
        "volume": v, "turnover": v * c[k],
    } for k, t in enumerate(times)]


T = ["09:30", "09:31", "09:32", "09:33", "09:34", "09:35"]


class TestPaperEnv(unittest.TestCase):
    def setUp(self):
        # 平坦的 6 根 bar，默认价格 100
        self.bars = mk(T, [100] * 6, [101] * 6, [99] * 6, [100] * 6)
        self.env = PaperEnv(self.bars, capital=10000)

    def test_market_buy_next_open_with_slippage_and_stop(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        ok, msg = env.apply_decision({"action": "buy", "qty": 100, "stop_loss": 95.0, "take_profit": 110.0, "reason": "t"}, self.bars[0], 0)
        self.assertTrue(ok, msg)
        self.assertIsNone(env.pos)  # 尚未成交
        # bar1: open=100 -> 成交 100.01；入场 bar 内不触发止损（low 99 > 95 也不影响）
        env.process_bar(1, self.bars[1])
        self.assertIsNotNone(env.pos)
        self.assertEqual(env.pos["entry_price"], 100.01)
        self.assertAlmostEqual(env.cash, 10000 - 100 * 100.01 - 1.0)  # 手续费 max(1, 0.5)=1
        # bar2 跌破止损 95：开 100，触发 -> min(100,95)-0.01 = 94.99
        b2 = dict(self.bars[2], low=94.0)
        env.process_bar(2, b2)
        self.assertIsNone(env.pos)
        self.assertEqual(len(env.trades), 1)
        tr = env.trades[0]
        self.assertEqual(tr["exit_reason"], "stop_loss")
        self.assertEqual(tr["exit_price"], 94.99)
        self.assertAlmostEqual(tr["gross_pnl"], (94.99 - 100.01) * 100, places=2)
        self.assertAlmostEqual(tr["fees"], 2.0)
        self.assertAlmostEqual(tr["net_pnl"], round((94.99 - 100.01) * 100 - 2.0, 2))

    def test_stop_has_priority_over_take_profit_and_entry_bar_inactive(self):
        env = self.env
        bars = mk(T, [100, 100, 100, 100, 100, 100], [101, 101, 120, 101, 101, 101],
                  [99, 99, 80, 99, 99, 99], [100] * 6)
        env.process_bar(0, bars[0])
        env.apply_decision({"action": "buy", "qty": 10, "stop_loss": 95, "take_profit": 105}, bars[0], 0)
        # bar1 成交且 entry bar 内不触发（high 101 未到 105，low 99 未到 95，本就不触发）
        env.process_bar(1, bars[1])
        self.assertIsNotNone(env.pos)
        # bar2 同时触及止损 95 与止盈 105 -> 止损优先
        env.process_bar(2, bars[2])
        self.assertIsNone(env.pos)
        self.assertEqual(env.trades[0]["exit_reason"], "stop_loss")

    def test_gap_through_stop_price(self):
        env = self.env
        bars = mk(T, [100, 100, 90, 100, 100, 100], [101, 101, 91, 101, 101, 101],
                  [99, 99, 89, 99, 99, 99], [100] * 6)
        env.process_bar(0, bars[0])
        env.apply_decision({"action": "buy", "qty": 10, "stop_loss": 95}, bars[0], 0)
        env.process_bar(1, bars[1])
        env.process_bar(2, bars[2])
        # 开盘 90 跳空低于止损 -> 按 90 - 0.01 成交
        self.assertEqual(env.trades[0]["exit_price"], 89.99)

    def test_limit_buy_fill_price_and_expiry(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        ok, _ = env.apply_decision({"action": "buy_limit", "qty": 50, "limit_price": 98.0, "reason": "t"}, self.bars[0], 0)
        self.assertTrue(ok)
        env.process_bar(1, self.bars[1])  # low 99 > 98 未成交
        self.assertIsNone(env.pos)
        self.assertIsNotNone(env.pending)
        # bar2 low 97 触及 -> min(98, open=100)=98 成交
        env.process_bar(2, dict(self.bars[2], low=97.0))
        self.assertIsNotNone(env.pos)
        self.assertEqual(env.pos["entry_price"], 98.0)

    def test_limit_gap_better_price(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        env.apply_decision({"action": "buy_limit", "qty": 10, "limit_price": 98.0}, self.bars[0], 0)
        env.process_bar(1, dict(self.bars[1], open=96.0, low=95.0))  # 开盘已低于限价 -> 按开盘 96 成交
        self.assertEqual(env.pos["entry_price"], 96.0)

    def test_limit_sell_short_and_take_profit(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        ok, _ = env.apply_decision({"action": "sell_limit", "qty": 10, "limit_price": 102.0, "stop_loss": 105.0, "take_profit": 96.0}, self.bars[0], 0)
        self.assertTrue(ok)
        env.process_bar(1, dict(self.bars[1], high=103.0))  # max(102, 100)=102 成交
        self.assertEqual(env.pos["side"], -1)
        self.assertEqual(env.pos["entry_price"], 102.0)
        env.process_bar(2, dict(self.bars[2], low=95.0))  # 止盈 96：min(open=100, 96)=96
        self.assertIsNone(env.pos)
        self.assertEqual(env.trades[0]["exit_reason"], "take_profit")
        self.assertEqual(env.trades[0]["exit_price"], 96.0)
        self.assertGreater(env.trades[0]["net_pnl"], 0)

    def test_cancel_and_eod_expiry(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        env.apply_decision({"action": "buy_limit", "qty": 10, "limit_price": 90.0}, self.bars[0], 0)
        oid = env.pending["id"]
        ok, msg = env.apply_decision({"action": "cancel", "order_id": oid + 5}, self.bars[0], 0)
        self.assertFalse(ok)
        ok, _ = env.apply_decision({"action": "cancel", "order_id": oid}, self.bars[0], 0)
        self.assertTrue(ok)
        self.assertIsNone(env.pending)
        # 再挂一单等到收盘自动撤销
        env.apply_decision({"action": "buy_limit", "qty": 10, "limit_price": 90.0}, self.bars[0], 0)
        for k in range(1, 6):
            env.process_bar(k, self.bars[k])
        self.assertIsNone(env.pos)
        env.settle_at_close(5, self.bars[5])
        self.assertIsNone(env.pending)

    def test_short_eod_forced_close(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        env.apply_decision({"action": "sell", "qty": 100}, self.bars[0], 0)
        env.process_bar(1, self.bars[1])
        self.assertEqual(env.pos["entry_price"], 99.99)
        last = dict(self.bars[5], close=99.0)
        env.process_bar(5, last)
        env.settle_at_close(5, last)
        self.assertIsNone(env.pos)
        tr = env.trades[0]
        self.assertEqual(tr["exit_reason"], "eod")
        self.assertEqual(tr["exit_price"], 99.01)  # 空头回补：close + 0.01
        self.assertGreater(tr["net_pnl"], 0)

    def test_rejections(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        bad = [
            {"action": "close"},                                              # 空仓不能平
            {"action": "buy", "qty": 0},                                      # qty 非正
            {"action": "buy", "qty": 10.5},                                   # qty 非整数
            {"action": "buy", "qty": 300},                                    # 名义 30000 > 20000
            {"action": "buy_limit", "qty": 10, "limit_price": 101.0},         # 买限价高于现价
            {"action": "sell_limit", "qty": 10, "limit_price": 99.0},         # 卖限价低于现价
            {"action": "buy", "qty": 10, "stop_loss": 101.0},                 # 多头止损高于现价
            {"action": "buy", "qty": 10, "take_profit": 99.0},                # 多头止盈低于现价
            {"action": "sell", "qty": 10, "stop_loss": 99.0},                 # 空头止损低于现价
            {"action": "foo"},
            {"action": "modify", "stop_loss": 98.0},                          # 空仓不能改
        ]
        for d in bad:
            ok, msg = env.apply_decision(d, self.bars[0], 0)
            self.assertFalse(ok, f"应被拒绝: {d} -> {msg}")
        self.assertIsNone(env.pending)
        self.assertIsNone(env.pos)

        ok, _ = env.apply_decision({"action": "buy", "qty": 150, "stop_loss": 98.0}, self.bars[0], 0)
        self.assertTrue(ok)  # 15000 <= 20000
        ok, _ = env.apply_decision({"action": "sell", "qty": 10}, self.bars[0], 0)
        self.assertFalse(ok)  # 已有挂单
        env.process_bar(1, self.bars[1])
        ok, _ = env.apply_decision({"action": "buy", "qty": 10}, self.bars[1], 1)
        self.assertFalse(ok)  # 已持仓
        ok, _ = env.apply_decision({"action": "modify", "stop_loss": 99.5, "take_profit": None}, self.bars[1], 1)
        self.assertTrue(ok)
        self.assertEqual(env.pos["stop_loss"], 99.5)
        self.assertIsNone(env.pos["take_profit"])
        ok, _ = env.apply_decision({"action": "modify", "stop_loss": None}, self.bars[1], 1)
        self.assertTrue(ok)
        self.assertIsNone(env.pos["stop_loss"])

    def test_manual_close_at_next_open(self):
        env = self.env
        env.process_bar(0, self.bars[0])
        env.apply_decision({"action": "buy", "qty": 10}, self.bars[0], 0)
        env.process_bar(1, self.bars[1])
        ok, _ = env.apply_decision({"action": "close"}, self.bars[1], 1)
        self.assertTrue(ok)
        self.assertIsNotNone(env.pos)  # 下一根才成交
        env.process_bar(2, dict(self.bars[2], open=105.0))  # 开盘 105 -> 105 - 0.01
        self.assertIsNone(env.pos)
        self.assertEqual(env.trades[0]["exit_price"], 104.99)
        self.assertGreater(env.trades[0]["net_pnl"], 0)


if __name__ == "__main__":
    unittest.main()
