# -*- coding: utf-8 -*-
"""多日策略修订战役（v2 tool-call agent）：逐交易日推进，策略跨日演化。

流程：
  for 每个交易日（从 --start 起，跳过周末/休市，由本地数据日期决定）:
      for attempt = 1 .. --max-attempts:
          注入当前策略 experience.md 跑一轮 run_agent.py → 收盘复盘 → 修订出下一版完整策略
          达标（空仓 或 胜率≥--min-win-rate 且 盈亏比≥--min-payoff）→ 进入下一交易日
      用满 --max-attempts 仍未达标 → 记录后进入下一交易日（策略继续带到下一天）

产物：
  runs/<date>_<tf>m_<model>_agent_aNN/        每次尝试的完整产物（看板可直接选看）
  runs/_campaign_<tf>m_<model>_agent/
      experience.md               当前策略（跨日、注入下一轮）
      lessons_<date>_aNN.md       每次尝试修订出的策略版本
      progress.json               每个交易日每次尝试的指标与是否达标
      campaign_summary.md         进度总表
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from sim.config import setup_utf8_stdio  # noqa: E402
from sim.env import Dataset  # noqa: E402
from sim.llm import LLMClient  # noqa: E402
from sim.strategy import build_revision_messages, write_strategy  # noqa: E402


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


def evaluate(m, min_wr, min_payoff):
    """达标判定：0 笔平仓（空仓）直接达标；否则 胜率≥min_wr 且 盈亏比≥min_payoff（无亏损单时视为满足）。"""
    n = m.get("num_trades") or 0
    if n == 0:
        return True, "空仓 0 笔，视为达标"
    wr = m.get("win_rate_pct")
    pf = m.get("payoff_ratio")
    wins = m.get("num_wins") or 0
    losses = m.get("num_losses") or 0
    c_wr = wr is not None and wr >= min_wr
    c_pf = (losses == 0 and wins > 0) or (pf is not None and pf >= min_payoff)
    pf_txt = "无亏损单" if (losses == 0 and wins > 0) else str(pf)
    detail = f"胜率 {wr}% {'✓' if c_wr else '✗'}（≥{min_wr}%）｜盈亏比 {pf_txt} {'✓' if c_pf else '✗'}（≥{min_payoff}）"
    return (c_wr and c_pf), detail


def write_campaign_summary(camp_dir, progress, min_wr, min_payoff):
    lines = [
        f"# 多日战役 {progress['settings']['start']} 起 · 目标：空仓 或（胜率 ≥ {min_wr}% 且 盈亏比 ≥ {min_payoff}）· 经验跨日累计",
        "",
        "| 日期 | 尝试 | 交易 | 胜率 | 盈亏比 | 净盈亏 | 收益率 | 回撤 | 当日状态 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for date in progress["order"]:
        day = progress["days"].get(date)
        if not day or not day["attempts"]:
            lines.append(f"| {date} | - | - | - | - | - | - | - | 未开始 |")
            continue
        for a in day["attempts"]:
            status = ""
            if a.get("passed"):
                status = "✅ 达标"
            elif a is day["attempts"][-1] and day.get("exhausted"):
                status = "❌ 次数用尽"
            lines.append(
                f"| {date} | a{a['attempt']:02d} | {a['num_trades']} | {a['win_rate_pct']}% | {a['payoff_ratio']} | "
                f"{a['net_pnl']:+.2f} | {a['return_pct']:+.2f}% | {a['max_drawdown_pct']}% | {status} |"
            )
    lines += ["", "## 当前累计经验（experience.md）", ""]
    exp_path = os.path.join(camp_dir, "experience.md")
    lines.append(Path(exp_path).read_text(encoding="utf-8").strip() if os.path.exists(exp_path) else "（暂无）")
    with open(os.path.join(camp_dir, "campaign_summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    setup_utf8_stdio()
    ap = argparse.ArgumentParser(description="多日经验回灌战役")
    ap.add_argument("--start", default="2023-12-02", help="首个交易日不早于该日期（周末/休市自动跳过）")
    ap.add_argument("--days", type=int, default=5, help="本次覆盖的交易日数量")
    ap.add_argument("--timeframe", type=int, default=3)
    ap.add_argument("--model", default=None)
    ap.add_argument("--capital", type=float, default=10000.0)
    ap.add_argument("--max-attempts", type=int, default=15, help="每个交易日最多尝试次数")
    ap.add_argument("--min-win-rate", type=float, default=65.0)
    ap.add_argument("--min-payoff", type=float, default=1.5)
    ap.add_argument("--lessons-max-tokens", type=int, default=8192)
    ap.add_argument("--lessons-style", choices=["strategy", "wenyan", "wudao"], default="strategy",
                    help="策略文风：strategy=执行规则，wenyan=浅近文言，wudao=现代汉语")
    ap.add_argument("--out", default=None, help="战役目录（默认 runs/_campaign_<tf>m_<model>_agent）")
    args = ap.parse_args()

    tf = args.timeframe
    ds = Dataset(tf=tf)
    dates = [d for d in ds.dates if d >= args.start][: args.days]
    if not dates:
        print(f"没有 >= {args.start} 的交易日数据", flush=True)
        return 1

    probe = LLMClient(model=args.model)
    model_id, provider = probe.model, probe.provider
    model_arg = args.model or f"{provider}/{model_id}"
    camp_dir = args.out or os.path.join(PROJECT_ROOT, "runs", f"_campaign_{tf}m_{model_id}_agent")
    os.makedirs(camp_dir, exist_ok=True)
    exp_path = os.path.join(camp_dir, "experience.md")
    prog_path = os.path.join(camp_dir, "progress.json")

    progress = _load_json(prog_path, None)
    if not progress:
        progress = {
            "settings": {"start": args.start, "days": args.days, "timeframe": tf, "model": model_id,
                         "capital": args.capital, "max_attempts_per_day": args.max_attempts,
                         "min_win_rate": args.min_win_rate, "min_payoff": args.min_payoff,
                         "lessons_style": args.lessons_style},
            "order": dates, "days": {},
        }
    print(f"=== 多日战役 | 交易日 {dates[0]} .. {dates[-1]}（{len(dates)} 天）| {tf}m | {provider}/{model_id} | "
          f"每日最多 {args.max_attempts} 次 | 达标: 空仓 或 (胜率≥{args.min_win_rate}% 且 盈亏比≥{args.min_payoff}) ===", flush=True)
    print(f"战役目录: {camp_dir}", flush=True)

    llm = LLMClient(model=model_arg, temperature=0.0, max_tokens=args.lessons_max_tokens, timeout=600)
    sub_env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    t_all = time.time()

    for date in dates:
        day = progress["days"].setdefault(date, {"date": date, "attempts": [], "passed": False, "exhausted": False})
        if day["passed"] or day["exhausted"]:
            continue
        print(f"\n########## {date}（{['周一','周二','周三','周四','周五','周六','周日'][dt.date.fromisoformat(date).weekday()]}）开始 ##########", flush=True)
        k = len(day["attempts"]) + 1
        while k <= args.max_attempts:
            attempt_dir = os.path.join(PROJECT_ROOT, "runs", f"{date}_{tf}m_{model_id}_agent_a{k:02d}")
            meta_path = os.path.join(attempt_dir, "meta.json")
            summary_path = os.path.join(attempt_dir, "summary.md")
            exp = Path(exp_path).read_text(encoding="utf-8").strip() if os.path.exists(exp_path) else None

            if os.path.exists(meta_path) and os.path.exists(summary_path):
                print(f"\n[{date} a{k:02d}] 复用已有结果: {os.path.basename(attempt_dir)}", flush=True)
            else:
                os.makedirs(attempt_dir, exist_ok=True)
                cmd = [
                    sys.executable, os.path.join(PROJECT_ROOT, "scripts", "run_agent.py"),
                    "--date", date, "--timeframe", str(tf), "--model", model_arg,
                    "--capital", str(args.capital), "--out", attempt_dir,
                ]
                if exp:
                    cmd += ["--experience-file", exp_path]
                log_path = os.path.join(attempt_dir, "run.log")
                print(f"\n[{date} a{k:02d}] 开始（注入经验: {'是' if exp else '否'}）... 日志: {os.path.relpath(log_path, PROJECT_ROOT)}", flush=True)
                t_run = time.time()
                for try_no in range(1, 4):  # 子进程异常退出（多为网络/API 临时故障）时整轮重试最多 3 次
                    with open(log_path, "w", encoding="utf-8") as lf:
                        proc = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, env=sub_env)
                    if proc.returncode == 0:
                        break
                    print(f"[{date} a{k:02d}] run_agent 异常退出（exit {proc.returncode}，第 {try_no}/3 次），查看 {log_path}", flush=True)
                    if try_no < 3:
                        time.sleep(5)
                if proc.returncode != 0:
                    raise RuntimeError(f"run_agent 失败（exit {proc.returncode}），查看 {log_path}")
                print(f"[{date} a{k:02d}] 模拟盘完成，用时 {time.time() - t_run:.0f}s", flush=True)

            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            m = meta["metrics"]
            with open(summary_path, encoding="utf-8") as f:
                summary_text = f.read()

            # 复盘 -> 与累计经验合并
            t_l = time.time()
            resp = llm.chat(build_revision_messages(attempt_dir, summary_text, m, args.lessons_style))
            lessons = (resp.get("content") or "").strip()
            if not lessons or resp.get("finish_reason") == "length":
                raise RuntimeError(f"{date} a{k} 未获得完整策略（finish={resp.get('finish_reason')}）")
            lessons_name = f"lessons_{date}_a{k:02d}.md"
            write_strategy(os.path.join(camp_dir, lessons_name), lessons)
            write_strategy(exp_path, lessons)

            passed, detail = evaluate(m, args.min_win_rate, args.min_payoff)
            record = {
                "attempt": k, "dir": os.path.basename(attempt_dir),
                "num_trades": m.get("num_trades"), "num_wins": m.get("num_wins"), "num_losses": m.get("num_losses"),
                "win_rate_pct": m.get("win_rate_pct"), "payoff_ratio": m.get("payoff_ratio"),
                "avg_win": m.get("avg_win"), "avg_loss": m.get("avg_loss"),
                "profit_factor": m.get("profit_factor"), "sharpe_ratio": m.get("sharpe_ratio"),
                "net_pnl": m.get("net_pnl"), "return_pct": m.get("return_pct"),
                "max_drawdown_pct": m.get("max_drawdown_pct"), "buy_hold_pct": m.get("buy_hold_pct"),
                "passed": passed, "detail": detail, "lessons_file": lessons_name,
                "lessons_latency_s": resp.get("latency_s"),
                "lessons_truncated": resp.get("finish_reason") == "length",
            }
            day["attempts"].append(record)
            if passed:
                day["passed"] = True
            _save_json(prog_path, progress)
            write_campaign_summary(camp_dir, progress, args.min_win_rate, args.min_payoff)

            print(
                f"[{date} a{k:02d}] 交易 {record['num_trades']} ({record['num_wins']}胜{record['num_losses']}负) | {detail} | "
                f"净利 {record['net_pnl']:+.2f} ({record['return_pct']:+.2f}%) | 回撤 {record['max_drawdown_pct']}% | "
                f"{'✅ 达标' if passed else '未达标'} | 经验提炼 {time.time() - t_l:.0f}s"
                + ("（截断）" if record["lessons_truncated"] else ""),
                flush=True,
            )
            if passed:
                print(f"\n🎯 {date} 第 {k} 次达标，进入下一交易日。", flush=True)
                break
            k += 1
        else:
            day["exhausted"] = True
            _save_json(prog_path, progress)
            write_campaign_summary(camp_dir, progress, args.min_win_rate, args.min_payoff)
            print(f"\n⚠️ {date} 用满 {args.max_attempts} 次未达标，带着累计经验进入下一交易日。", flush=True)

    print(f"\n=== 战役阶段结束，总用时 {time.time() - t_all:.0f}s ===", flush=True)
    for date in dates:
        day = progress["days"].get(date, {})
        st = "✅ 达标" if day.get("passed") else ("❌ 次数用尽" if day.get("exhausted") else "未开始")
        atts = day.get("attempts", [])
        last = atts[-1] if atts else None
        extra = f"（第 {last['attempt']} 次, 交易 {last['num_trades']}, 胜率 {last['win_rate_pct']}%, 盈亏比 {last['payoff_ratio']}, 净利 {last['net_pnl']:+.2f}）" if last else ""
        print(f"  {date}: {st} {extra}", flush=True)
    print(f"汇总: {os.path.join(camp_dir, 'campaign_summary.md')}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
