"""收盘后以本轮真实输入和执行记录为依据，修订下一轮策略。"""
import csv
import json
import os
import tempfile
from pathlib import Path



def build_revision_messages(attempt_dir, summary, metrics, style="strategy"):
    directory = Path(attempt_dir)
    source = directory / "experience_in.md"
    previous = source.read_text(encoding="utf-8").strip() if source.exists() else "该历史运行未保存输入策略；只能依据当时记录作归因。"
    events = []
    with (directory / "decisions.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            bar = json.loads(line)
            replies = []
            for call in bar.get("tools", []):
                result = call["result"]
                if call["name"] not in ("get_state", "get_bars") or result.startswith("错误"):
                    replies.append(f"{call['name']} → {result}")
            if replies:
                events.append(f"{bar['time_et']} {'；'.join(replies)}")
    with (directory / "trades.csv").open(encoding="utf-8", newline="") as stream:
        trades = [{key: row.get(key) for key in ("no", "side", "qty", "entry_time", "exit_time",
                                                  "exit_reason", "fees", "net_pnl")} for row in csv.DictReader(stream)]
    system = """你负责为下一轮 SPY 模拟盘修订交易决策方法。交付一份可独立使用的完整策略。
对照旧策略、实际成交、工具回执、扣费后表现与复盘。成交和回执是事实，复盘中的归因与错过的机会是假设。
找出哪个决策条件需要调整，优先只改一条。保留仍有依据的规则；样本不足、单次盈亏或纯执行错误，允许原样返回旧策略。
把规则写成盘中可观察的条件、对应动作和失效或观望条件，覆盖入场与持仓管理。只使用模型可见的数据。
固定交易规则、仓位档位、风控和工具协议由系统提供，不得改写。勿记忆日期、具体时刻、绝对价位、当天方向或收盘结果。
同一日反复回放属于练习。没有新日期的证据，不声称泛化改善。只输出下一轮可执行的策略正文，最多六条。"""
    if style == "wenyan":
        system += "用简明浅近的文言表达，条件与动作须清楚。"
    elif style == "wudao":
        system += "用现代汉语第一人称表达。"
    else:
        system += ("用简洁的现代汉语分条书写执行规则，可用编号或短标题；不要使用文言文或第一人称心得体。"
                   "旧策略若是文言文或心得体，先改写为现代汉语规则，再据此修订。")
    evidence = {"指标": metrics, "成交": trades, "订单回执": events}
    return [{"role": "system", "content": system},
            {"role": "user", "content": f"【本轮执行的策略】\n{previous}\n\n【执行记录】\n"
             + json.dumps(evidence, ensure_ascii=False) + f"\n\n【收盘复盘】\n{summary}"}]


def write_strategy(path, text):
    """读者只能看到上一版或完整的新版本。"""
    path = Path(path)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
