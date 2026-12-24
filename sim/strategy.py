"""收盘后以本轮真实输入和执行记录为依据，修订下一轮策略。"""
import csv
import json
import os
import re
import tempfile
from pathlib import Path

# 修订器有时会带标题或“沿用/本轮唯一修改”之类的元注解；注入提示词前清掉，只保留恒常规则正文。
_TITLE_LINE = re.compile(r"^\s*(?:#{1,6}\s*)?\*\*\s*(?:下一轮|本轮|交易)?策略[^*]*\*\*\s*$")
_ANNOTATION = re.compile(r"\s*[（(]\s*(?:沿用|本轮唯一修改|本轮修改|唯一修改|本轮新增|新增|保留|调整|修改|未改|不变)\s*[）)]")


def clean_strategy(text):
    """去掉策略首行的“下一轮策略”式标题与条目上的（沿用）/（本轮修改）注解。"""
    lines = (text or "").strip().splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and _TITLE_LINE.match(lines[0]):
        lines.pop(0)
    return _ANNOTATION.sub("", "\n".join(lines)).strip()


def build_revision_messages(attempt_dir, summary, metrics, style="strategy"):
    directory = Path(attempt_dir)
    source = directory / "experience_in.md"
    previous = (clean_strategy(source.read_text(encoding="utf-8"))
                if source.exists() else "该历史运行未保存输入策略；只能依据当时记录作归因。")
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
同一日反复回放属于练习。没有新日期的证据，不声称泛化改善。
只输出可直接执行的策略正文，最多六条，像你自己一贯遵守的交易原则那样写；不要标题、版本号、“下一轮/本轮”“沿用/修改”等说明或注解，也不要描述与旧策略的差异。"""
    if style == "wenyan":
        system += "用简明浅近的文言表达，条件与动作须清楚。"
    elif style == "wudao":
        system += "用现代汉语第一人称表达。"
    else:
        system += "用简洁的现代汉语分条书写执行规则，可用编号或短标题；不要使用文言文或第一人称心得体。"
    evidence = {"指标": metrics, "成交": trades, "订单回执": events}
    return [{"role": "system", "content": system},
            {"role": "user", "content": f"【旧策略】\n{previous}\n\n【执行记录】\n"
             + json.dumps(evidence, ensure_ascii=False) + f"\n\n【收盘复盘】\n{summary}"}]


def write_strategy(path, text):
    """读者只能看到上一版或完整的新版本。"""
    path = Path(path)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(clean_strategy(text) + "\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
