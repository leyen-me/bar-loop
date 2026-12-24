import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import run_agent, run_campaign, serve_dashboard
from sim.prompt_agent import INITIAL_STRATEGY
from sim.strategy import clean_strategy


class AgentLoopTest(unittest.TestCase):
    def test_clean_strategy_strips_title_and_meta_annotations(self):
        raw = """**下一轮策略（SPY 模拟盘）**

1. **盘型判定（沿用）**
开盘后先看结构。
2. **入场空间校验（本轮唯一修改）**
满足三条才入场。"""
        self.assertEqual(clean_strategy(raw),
                         "1. **盘型判定**\n开盘后先看结构。\n2. **入场空间校验**\n满足三条才入场。")

    def test_trim_keeps_active_call_and_its_reply_together(self):
        system = {"role": "system", "content": "fixed"}
        old = [{"role": "user", "content": "x"*1000}, {"role": "assistant", "content": "wait"}]
        active = [{"role": "user", "content": "bar"}, {"role": "assistant", "tool_calls": [{"id": "a"}]},
                  {"role": "tool", "tool_call_id": "a", "content": "ok"}]
        messages = [system, *old, *active]
        self.assertEqual(run_agent.trim_history(messages, 400), 1)
        self.assertEqual(messages, [system, *active])

    def test_strategy_reaches_next_day_after_invalid_tool_arguments(self):
        dates = ["2023-12-04", "2023-12-05"]
        revision = "若回踩后未收回关键位，继续观望；确认收回才评估入场。"
        systems, revisions, next_turns = [], [], []

        class Data:
            def __init__(self, tf):
                self.dates = dates

            def day(self, date):
                return [dict(date=date, time=t, et=f"{date}T{t}:00-05:00", open=100, high=101,
                             low=99, close=100, volume=100, turnover=10000) for t in ["09:30", "09:33", "09:36"]]

        class Model:
            model, provider, context_limit = "mock", "local", 100000

            def __init__(self, **kwargs):
                pass

            def chat(self, messages, tools=None, **kwargs):
                response = dict(content="观望", tool_calls=[], usage={}, latency_s=0, finish_reason="stop")
                if tools and len(messages)==2:
                    systems.append(messages[0]["content"])
                    response["tool_calls"] = [dict(id="one", name="place_order", arguments="[]")]
                elif tools and messages[-1]["role"] == "user":
                    next_turns.append([m["role"] for m in messages])
                elif tools:
                    self_message = messages[-1]
                    assert self_message["role"] == "tool" and "JSON 对象" in self_message["content"]
                elif "下一轮 SPY" in messages[0]["content"]:
                    revisions.append(messages[1]["content"])
                    response["content"] = revision
                return response

        def run_child(command, **_kwargs):
            with patch.object(sys, "argv", command[1:]):
                run_agent.main()
            return SimpleNamespace(returncode=0)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), (
            patch.multiple(run_campaign, PROJECT_ROOT=tmp, Dataset=Data, LLMClient=Model)
        ), patch.multiple(run_agent, Dataset=Data, LLMClient=Model, BarProvider=lambda: None,
                          build_day_context=lambda *_: "相同的测试背景"), (
            patch.object(run_campaign.subprocess, "run", side_effect=run_child)
        ), patch.object(sys, "argv", ["campaign", "--start", dates[0], "--days", "2"]):
            self.assertEqual(run_campaign.main(), 0)
            self.assertEqual(len(revisions), 2)
            self.assertIn(INITIAL_STRATEGY, revisions[0])
            self.assertIn("参数必须是 JSON 对象", revisions[0])
            self.assertIn(revision, revisions[1])
            # 策略在系统提示词中（day2 换成修订后的版本）；逐 bar 用户消息只有当前 K 线
            self.assertIn(INITIAL_STRATEGY, systems[0])
            self.assertNotIn("【本轮策略】", systems[0])
            self.assertNotIn(revision, systems[0])
            self.assertIn(revision, systems[1])
            day2 = next((Path(tmp)/"runs").glob(dates[1]+"*"))
            self.assertEqual((day2/"experience_in.md").read_text(encoding="utf-8").strip(), revision)
            self.assertEqual(next_turns, [["system", "user", "assistant", "tool", "assistant", "user"]]*2)
            chat = serve_dashboard.load_run(day2.parent, day2.name)["chat"]
            self.assertEqual([m["role"] for m in chat],
                             ["system", "user", "assistant", "tool", "assistant", "user", "assistant", "event"])
            self.assertEqual(chat[2]["tool_calls"][0]["id"], chat[3]["tool_call_id"])
            record = json.loads((day2/"decisions.jsonl").read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["prompt_user"],
                             "【当前 K 线】09:30 ET  开 100.00  高 101.00  低 99.00  收 100.00  量 100")
            for hidden in ("本轮策略", "账户与持仓", "你之前的操作", "下一步", revision):
                self.assertNotIn(hidden, record["prompt_user"])
            self.assertFalse(record["accepted"])
