# -*- coding: utf-8 -*-
"""模拟盘实时看板服务器（只读文件，不影响正在运行的 run_sim.py）。

- 静态页面：dashboard/index.html
- GET /api/runs                     运行列表
- GET /api/run/<name>/snapshot      当前完整快照（JSON）
- GET /api/run/<name>/stream        SSE 订阅：文件一有变化就推送 event: state

用法：
    python scripts/serve_dashboard.py            # http://127.0.0.1:8787
    python scripts/serve_dashboard.py --port 9000
"""
import argparse
import csv
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from sim.config import setup_utf8_stdio  # noqa: E402

INDEX_HTML = os.path.join(PROJECT_ROOT, "dashboard", "index.html")
WATCH_FILES = ("chat.jsonl", "decisions.jsonl", "trades.csv", "equity.csv", "summary.md", "meta.json")


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _read_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass  # 正在写入的半行
    except FileNotFoundError:
        pass
    return out


def _read_csv(path):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def _read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (FileNotFoundError, UnicodeDecodeError):
        return None


def signature(run_dir):
    sig = []
    for name in WATCH_FILES:
        p = os.path.join(run_dir, name)
        try:
            st = os.stat(p)
            sig.append((name, st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append((name, 0, 0))
    return tuple(sig)


def list_runs(runs_dir):
    runs = []
    if not os.path.isdir(runs_dir):
        return runs
    for name in os.listdir(runs_dir):
        d = os.path.join(runs_dir, name)
        if not os.path.isdir(d):
            continue
        if not (os.path.exists(os.path.join(d, "decisions.jsonl")) or os.path.exists(os.path.join(d, "meta.json"))):
            continue
        meta = _read_json(os.path.join(d, "meta.json"))
        dec = _read_jsonl(os.path.join(d, "decisions.jsonl"))
        parts = name.split("_", 2)  # <date>_<tf>m_<model>
        tfm = parts[1] if len(parts) > 1 and parts[1].endswith("m") and parts[1][:-1].isdigit() else None
        runs.append({
            "name": name,
            "status": "finished" if meta else "running",
            "date": parts[0] if parts else name,
            "timeframe": (meta.get("params", {}).get("timeframe") if meta else (int(tfm[:-1]) if tfm else None)),
            "model": (meta or {}).get("model") or (parts[2] if len(parts) > 2 else ""),
            "bars_done": len(dec),
            "bars_total": (meta or {}).get("bars"),
            "net_pnl": (meta or {}).get("metrics", {}).get("net_pnl"),
            "return_pct": (meta or {}).get("metrics", {}).get("return_pct"),
            "mtime": max(
                (os.stat(os.path.join(d, f)).st_mtime for f in WATCH_FILES if os.path.exists(os.path.join(d, f))),
                default=0,
            ),
        })
    runs.sort(key=lambda r: (0 if r["status"] == "running" else 1, -r["mtime"]))
    return runs


def _short_action(d):
    """把一条决策记录压缩成给前端用的结构。"""
    dec = d.get("decision") or {}
    state = d.get("state") or {}
    pos = state.get("position")
    action = {
        "idx": d.get("idx"),
        "time": d.get("time_et"),
        "action": dec.get("action"),
        "qty": dec.get("qty"),
        "limit_price": dec.get("limit_price"),
        "stop_loss": dec.get("stop_loss"),
        "take_profit": dec.get("take_profit"),
        "order_id": dec.get("order_id"),
        "reason": dec.get("reason") or "",
        "accepted": d.get("accepted"),
        "env_msg": d.get("env_msg") or "",
        "reasoning": (d.get("reasoning") or "")[:6000],
        "latency_s": d.get("latency_s"),
        "retry_used": d.get("retry_used", False),
        "tool_steps": d.get("tool_steps"),
        "tools": [
            {"name": t.get("name"), "arguments": str(t.get("arguments") or "")[:400], "result": str(t.get("result") or "")[:400]}
            for t in (d.get("tools") or [])
        ],
        "notices": [
            {"kind": n.get("kind"), "text": str(n.get("text") or "").strip()[:300], "net_pnl": n.get("net_pnl"),
             "exit_reason": n.get("exit_reason"), "reduce_only": n.get("reduce_only"),
             "side": n.get("side"), "price": n.get("price"), "qty": n.get("qty"), "role": n.get("role")}
            for n in (d.get("notices") or [])
        ],
        "context_tokens": d.get("context_tokens") if d.get("context_tokens") is not None else ((d.get("usage") or {}).get("prompt_tokens") or 0),
    }
    return action


def recorded_chat(run_dir, decisions):
    path = os.path.join(run_dir, "chat.jsonl")
    if os.path.isfile(path):
        return _read_jsonl(path)
    # Old runs have no wire transcript. Present only content actually recorded.
    chat = []
    for d in decisions:
        stamp = {"idx": d.get("idx"), "time": d.get("time_et")}
        if d.get("prompt_user"):
            chat.append({**stamp, "role": "user", "content": d["prompt_user"], "notices": d.get("notices")})
        for tool in d.get("tools") or []:
            chat.append({**stamp, "role": "record", "name": tool.get("name"),
                         "arguments": tool.get("arguments"), "content": tool.get("result")})
        text = d.get("raw_content")
        chat.append({**stamp, "role": ("event" if "达到最大工具步数" in (text or "") else "assistant") if text else "record",
                     "content": text or (d.get("decision") or {}).get("reason") or "",
                     "reasoning": d.get("reasoning")})
    return chat


_MARKET_CACHE = {}


def _market_bars(date, tf):
    """本地行情 CSV 中该交易日的完整 K 线，让图表不依赖 agent 首根决策即可出图。"""
    if not date or tf in (None, ""):
        return []
    try:
        tf = int(tf)
    except (TypeError, ValueError):
        return []
    fname = "SPY_1m_intraday.csv" if tf == 1 else f"SPY_{tf}m_intraday.csv"
    path = os.path.join(PROJECT_ROOT, "data", fname)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    key = (path, mtime, date)
    if key in _MARKET_CACHE:
        return _MARKET_CACHE[key]
    bars = []
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                et = r.get("datetime_et") or ""
                if et[:10] != date:
                    continue
                bars.append({
                    "time": et[11:16], "datetime": et,
                    "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
                    "close": float(r["close"]), "volume": int(r["volume"]),
                })
    except (OSError, KeyError, ValueError):
        return []
    _MARKET_CACHE.clear()
    _MARKET_CACHE[key] = bars
    return bars


def load_run(runs_dir, name):
    run_dir = os.path.join(runs_dir, name)
    dec = _read_jsonl(os.path.join(run_dir, "decisions.jsonl"))
    meta = _read_json(os.path.join(run_dir, "meta.json"))
    summary = _read_text(os.path.join(run_dir, "summary.md"))
    trades = _read_csv(os.path.join(run_dir, "trades.csv"))
    equity_csv = _read_csv(os.path.join(run_dir, "equity.csv"))

    bars, equity, actions = [], [], []
    last_state = None
    for d in dec:
        b = d.get("bar") or {}
        bars.append({
            "time": d.get("time_et"), "datetime": d.get("datetime_et"),
            "open": b.get("open"), "high": b.get("high"), "low": b.get("low"),
            "close": b.get("close"), "volume": b.get("volume"),
        })
        st = d.get("state") or {}
        equity.append({"time": d.get("time_et"), "equity": st.get("equity"),
                       "cash": st.get("cash"), "position": st.get("position")})
        actions.append(_short_action(d))
        last_state = st

    # 收盘后若已有 equity.csv / meta.json，用最终数据补齐最后一个点
    final_equity = None
    if meta:
        final_equity = meta.get("metrics", {}).get("final_equity")
    elif equity_csv:
        try:
            final_equity = float(equity_csv[-1]["equity"])
        except Exception:
            final_equity = None
    if final_equity is not None:
        last_time = equity_csv[-1]["time"] if equity_csv else (bars[-1]["time"] if bars else None)
        if equity and equity[-1]["time"] == last_time:
            equity[-1]["equity"] = final_equity
        else:
            equity.append({"time": last_time, "equity": final_equity, "cash": None, "position": None})

    total_bars = None
    if meta:
        total_bars = meta.get("bars")

    # 上下文占用（tokens）：最近一次请求的 messages 全量大小 vs 模型上下文窗口（默认 1,048,576）
    ctx_limit = (meta or {}).get("context_limit") or (dec[-1].get("context_limit") if dec else None) or 1048576
    ctx_series = [a.get("context_tokens") or 0 for a in actions]
    ctx_cur = ctx_series[-1] if ctx_series else 0
    ctx_max = max(ctx_series) if ctx_series else 0
    ctx_cum = sum(((d.get("usage") or {}).get("prompt_tokens") or 0) for d in dec)
    context = {
        "limit": ctx_limit, "tokens": ctx_cur, "max_tokens": ctx_max,
        "remaining": ctx_limit - ctx_cur, "remaining_at_max": ctx_limit - ctx_max,
        "pct_used": round(ctx_cur / ctx_limit * 100, 3) if ctx_limit else 0,
        "cum_prompt_tokens": ctx_cum,
    }
    parts = name.split("_", 2)
    run_date = (meta or {}).get("date") or (parts[0] if parts and len(parts[0]) == 10 and parts[0][4] == "-" else None)
    run_tf = ((meta or {}).get("params") or {}).get("timeframe")
    if run_tf is None and len(parts) > 1 and parts[1].endswith("m") and parts[1][:-1].isdigit():
        run_tf = int(parts[1][:-1])
    day_bars = _market_bars(run_date, run_tf)

    return {
        "context": context,
        "chat": recorded_chat(run_dir, dec),
        "name": name,
        "status": "finished" if meta else "running",
        "bars": bars,
        "day_bars": day_bars,
        "equity": equity,
        "actions": actions,
        "position": (last_state or {}).get("position"),
        "pending": (last_state or {}).get("pending"),
        "orders": (last_state or {}).get("orders") or [],
        "cash": (last_state or {}).get("cash"),
        "equity_last": final_equity if final_equity is not None else (last_state or {}).get("equity"),
        "total_bars": total_bars,
        "capital": (meta or {}).get("params", {}).get("capital", 10000.0),
        "trades": trades,
        "summary": summary,
        "meta": meta,
        "updated_at": time.time(),
    }


class Handler(BaseHTTPRequestHandler):
    runs_dir = None
    server_version = "SimDashboard/1.0"

    # ---- helpers ----
    def _send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _run_name_ok(self, name):
        return name and os.path.basename(name) == name and os.path.isdir(os.path.join(self.runs_dir, name))

    # ---- routes ----
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                html = _read_text(INDEX_HTML) or "<h1>dashboard/index.html 不存在</h1>"
                self._send(200, html, "text/html; charset=utf-8")
            elif path == "/api/runs":
                self._json({"runs": list_runs(self.runs_dir)})
            elif path.startswith("/api/run/") and path.endswith("/snapshot"):
                name = unquote(path[len("/api/run/"):-len("/snapshot")].strip("/"))
                if not self._run_name_ok(name):
                    return self._json({"error": "run not found"}, 404)
                self._json(load_run(self.runs_dir, name))
            elif path.startswith("/api/run/") and path.endswith("/stream"):
                name = unquote(path[len("/api/run/"):-len("/stream")].strip("/"))
                if not self._run_name_ok(name):
                    return self._json({"error": "run not found"}, 404)
                self._sse(name)
            else:
                self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as ex:  # 不让单次请求错误打死服务
            try:
                self._json({"error": f"{type(ex).__name__}: {ex}"}, 500)
            except Exception:
                pass

    def _sse(self, name):
        run_dir = os.path.join(self.runs_dir, name)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        last_sig = None
        last_beat = time.time()
        try:
            self.wfile.write(b"retry: 1500\n\n")
            while True:
                cur = signature(run_dir)
                if cur != last_sig:
                    payload = json.dumps(load_run(self.runs_dir, name), ensure_ascii=False)
                    self.wfile.write(("event: state\ndata: " + payload + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                    last_sig = cur
                    last_beat = time.time()
                elif time.time() - last_beat > 10:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_beat = time.time()
                # 运行结束且已推送过终态：继续保活，客户端可随时断开
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            return

    def log_message(self, fmt, *args):  # 只打印 API 请求，不打印轮询噪音
        pass


def main():
    setup_utf8_stdio()
    ap = argparse.ArgumentParser(description="模拟盘实时看板")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--runs-dir", default=os.path.join(PROJECT_ROOT, "runs"))
    args = ap.parse_args()

    class Server(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            import sys
            ex = sys.exc_info()[1]
            if isinstance(ex, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError)):
                return  # 浏览器刷新 / 关闭 SSE 连接时的正常断连，不打印堆栈
            super().handle_error(request, client_address)

    Handler.runs_dir = args.runs_dir
    httpd = Server((args.host, args.port), Handler)
    httpd.daemon_threads = True
    print(f"模拟盘看板: http://{args.host}:{args.port}  (runs: {args.runs_dir})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
