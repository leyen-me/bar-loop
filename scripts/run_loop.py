# -*- coding: utf-8 -*-
"""反复重做同一交易日：每次收盘后把复盘提炼成“交易纪律”，注入下一次的提示词，直到达标或达到最大次数。

达标条件：
  - 空仓（0 笔平仓）视为达标（允许不交易）；
  - 否则：胜率 >= --min-win-rate（默认 65%）且 盈亏比（平均盈利 / 平均亏损，按净盈亏）>= --min-payoff（默认 1.5，即“至少 1:1.5”；只有盈利单没有亏损单时视为满足）；
  - --min-trades 默认 0（不限制交易笔数）。

产物：
  runs/<date>_<tf>m_<model>_a01, _a02, ...   每次尝试是一次完整的 run_sim（看板可直接选看）
  runs/<date>_<tf>m_<model>_loop/
      experience.md        当前累计经验（注入下一次提示词）
      lessons_aNN.md       第 NN 次复盘提炼出的经验
      progress.json        每次尝试的指标与是否达标
      loop_summary.md      进度表
      loop.log             后台运行日志（由启动命令重定向）

用法：
    python scripts/run_loop.py --date 2023-12-01 --max-attempts 15
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from sim.config import setup_utf8_stdio  # noqa: E402
from sim.llm import LLMClient  # noqa: E402
from sim.strategy import build_revision_messages, write_strategy  # noqa: E402
from sim.prompt import build_lessons_messages  # noqa: E402


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _criteria(m, args):
    """返回 (交易数达标, 胜率达标, 盈亏比达标, 是否达标)。0 笔交易直接视为达标；只有盈利单无亏损单时盈亏比视为满足。"""
    n = m.get("num_trades") or 0
    if n == 0:
        return True, True, True, True
    wr = m.get("win_rate_pct")
    pf = m.get("payoff_ratio")
    wins = m.get("num_wins") or 0
    losses = m.get("num_losses") or 0
    c_trades = n >= args.min_trades
    c_wr = wr is not None and wr >= args.min_win_rate
    c_pf = (losses == 0 and wins > 0) or (pf is not None and pf >= args.min_payoff)
    return c_trades, c_wr, c_pf, (c_trades and c_wr and c_pf)


def _write_summary_md(loop_dir, progress, args):
    lines = [
        f"# 循环复盘 {args.date}（{args.timeframe}m，目标：空仓或 胜率 ≥ {args.min_win_rate}%、盈亏比 ≥ {args.min_payoff}）",
        "",
        "| 尝试 | 交易数 | 胜率 | 盈亏比 | 均盈/均亏 | 净盈亏 | 收益率 | 最大回撤 | 是否达标 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for a in progress["attempts"]:
        lines.append(
            f"| {a['attempt']} | {a['num_trades']} | {a['win_rate_pct']}% | {a['payoff_ratio']} | "
            f"{a['avg_win']}/{a['avg_loss']} | {a['net_pnl']:+.2f} | {a['return_pct']:+.2f}% | "
            f"{a['max_drawdown_pct']}% | {'✅ 达标' if a['passed'] else '否'} |"
        )
    lines.append("")
    lines.append("## 当前经验（experience.md）")
    lines.append("")
    exp_path = os.path.join(loop_dir, "experience.md")
    lines.append(Path(exp_path).read_text(encoding="utf-8").strip() if os.path.exists(exp_path) else "（暂无）")
    lines.append("")
    with open(os.path.join(loop_dir, "loop_summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def main():
    setup_utf8_stdio()
    ap = argparse.ArgumentParser(description="经验回灌循环，直到胜率/盈亏比达标")
    ap.add_argument("--date", required=True)
    ap.add_argument("--agent", action="store_true", help="使用 v2 tool-call agent（run_agent.py）；默认 v1 run_sim.py")
    ap.add_argument("--timeframe", type=int, default=3)
    ap.add_argument("--model", default=None)
    ap.add_argument("--capital", type=float, default=10000.0)
    ap.add_argument("--max-attempts", type=int, default=15)
    ap.add_argument("--min-trades", type=int, default=0, help="达标所需的最少平仓交易数（0=不限制）")
    ap.add_argument("--min-win-rate", type=float, default=65.0)
    ap.add_argument("--min-payoff", type=float, default=1.5, help="盈亏比下限（平均盈利/平均亏损），默认 1.5 即至少 1:1.5")
    ap.add_argument("--lessons-max-tokens", type=int, default=8192)
    ap.add_argument("--lessons-style", choices=["strategy", "wenyan", "wudao"], default=None,
                    help="策略文风：strategy=执行规则，wenyan=浅近文言，wudao=现代汉语")
    args = ap.parse_args()

    if args.lessons_style == "strategy" and not args.agent:
        ap.error("--lessons-style strategy 需要 --agent")

    probe = LLMClient(model=args.model)
    model_id, provider = probe.model, probe.provider
    suffix = "_agent" if args.agent else ""
    base = os.path.join(PROJECT_ROOT, "runs", f"{args.date}_{args.timeframe}m_{model_id}{suffix}")
    loop_dir = base + "_loop"
    os.makedirs(loop_dir, exist_ok=True)
    exp_path = os.path.join(loop_dir, "experience.md")
    prog_path = os.path.join(loop_dir, "progress.json")
    progress = _load_json(prog_path, {"attempts": []})

    print(f"=== 循环复盘 {args.date} | {args.timeframe}m | {provider}/{model_id} | "
          f"runner={'run_agent(tool-call)' if args.agent else 'run_sim(json)'} | "
          f"最多 {args.max_attempts} 次 | 目标: 空仓 或 (胜率≥{args.min_win_rate}% 且 盈亏比≥{args.min_payoff}) ===", flush=True)

    if progress["attempts"] and progress["attempts"][-1].get("passed"):
        print("上次循环已达标，无需继续。", flush=True)
        return 0

    model_arg = args.model or f"{provider}/{model_id}"
    llm = LLMClient(model=model_arg, temperature=0.0, max_tokens=args.lessons_max_tokens, timeout=600)
    sub_env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    k = (progress["attempts"][-1]["attempt"] if progress["attempts"] else 0) + 1
    t_all = time.time()

    while k <= args.max_attempts:
        attempt_dir = f"{base}_a{k:02d}"
        meta_path = os.path.join(attempt_dir, "meta.json")
        summary_path = os.path.join(attempt_dir, "summary.md")
        exp = Path(exp_path).read_text(encoding="utf-8").strip() if os.path.exists(exp_path) else None

        if os.path.exists(meta_path) and os.path.exists(summary_path):
            print(f"\n[attempt {k:02d}] 复用已有结果: {os.path.basename(attempt_dir)}", flush=True)
        else:
            os.makedirs(attempt_dir, exist_ok=True)
            script = "run_agent.py" if args.agent else "run_sim.py"
            cmd = [
                sys.executable, os.path.join(PROJECT_ROOT, "scripts", script),
                "--date", args.date, "--timeframe", str(args.timeframe), "--model", model_arg,
                "--capital", str(args.capital), "--out", attempt_dir,
            ]
            if exp:
                cmd += ["--experience-file", exp_path]
            log_path = os.path.join(attempt_dir, "run.log")
            print(f"\n[attempt {k:02d}] 开始模拟盘（注入经验: {'是' if exp else '否'}）... 日志: {log_path}", flush=True)
            t_run = time.time()
            with open(log_path, "w", encoding="utf-8") as lf:
                proc = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, env=sub_env)
            if proc.returncode != 0:
                raise RuntimeError(f"run_sim 失败（exit {proc.returncode}），查看 {log_path}")
            print(f"[attempt {k:02d}] 模拟盘完成，用时 {time.time() - t_run:.0f}s", flush=True)

        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        m = meta["metrics"]
        with open(summary_path, encoding="utf-8") as f:
            summary_text = f.read()

        # 复盘 -> 经验规则（与已有经验合并）
        t_l = time.time()
        if args.agent:
            messages = build_revision_messages(attempt_dir, summary_text, m, args.lessons_style or "strategy")
        else:
            messages = build_lessons_messages(args.date, summary_text, exp, style=args.lessons_style or "wenyan")
        resp = llm.chat(messages)
        lessons = (resp.get("content") or "").strip()
        if not lessons or resp.get("finish_reason") == "length":
            raise RuntimeError(f"第 {k} 次未获得完整策略（finish={resp.get('finish_reason')}）")
        lessons_path = os.path.join(loop_dir, f"lessons_a{k:02d}.md")
        write_strategy(lessons_path, lessons)
        write_strategy(exp_path, lessons)

        c_trades, c_wr, c_pf, passed = _criteria(m, args)
        record = {
            "attempt": k, "dir": os.path.basename(attempt_dir),
            "num_trades": m.get("num_trades"), "num_wins": m.get("num_wins"), "num_losses": m.get("num_losses"),
            "win_rate_pct": m.get("win_rate_pct"), "payoff_ratio": m.get("payoff_ratio"),
            "avg_win": m.get("avg_win"), "avg_loss": m.get("avg_loss"),
            "profit_factor": m.get("profit_factor"), "sharpe_ratio": m.get("sharpe_ratio"),
            "net_pnl": m.get("net_pnl"), "return_pct": m.get("return_pct"),
            "max_drawdown_pct": m.get("max_drawdown_pct"), "buy_hold_pct": m.get("buy_hold_pct"),
            "passed": passed, "lessons_latency_s": resp.get("latency_s"),
            "lessons_truncated": resp.get("finish_reason") == "length",
        }
        progress["attempts"].append(record)
        _save_json(prog_path, progress)
        _write_summary_md(loop_dir, progress, args)

        print(
            f"[attempt {k:02d}] 交易 {record['num_trades']} ({record['num_wins']}胜{record['num_losses']}负) | "
            f"胜率 {record['win_rate_pct']}% {'✓' if c_wr else '✗'} | "
            f"盈亏比 {record['payoff_ratio']} {'✓' if c_pf else '✗'} "
            f"(均盈 {record['avg_win']} / 均亏 {record['avg_loss']}) | "
            f"净利 {record['net_pnl']:+.2f} ({record['return_pct']:+.2f}%) | 回撤 {record['max_drawdown_pct']}% | "
            f"交易数 {'✓' if c_trades else '✗'} | {'✅ 达标' if passed else '未达标'} | 经验提炼 {time.time() - t_l:.0f}s"
            + ("（输出被截断）" if record["lessons_truncated"] else ""),
            flush=True,
        )
        if passed:
            print(f"\n🎯 第 {k} 次尝试达标！总用时 {time.time() - t_all:.0f}s", flush=True)
            break
        k += 1
    else:
        print(f"\n达到最大尝试次数 {args.max_attempts}，仍未达标。总用时 {time.time() - t_all:.0f}s", flush=True)

    print(f"汇总: {os.path.join(loop_dir, 'loop_summary.md')}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
