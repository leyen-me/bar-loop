# trading

基于长桥（Longport）OpenAPI 的行情数据工程。

## 目录结构

```
trading/
├── data/                          # 生成的 CSV 数据（已 gitignore）
│   ├── SPY_1m_intraday.csv
│   ├── SPY_2m_intraday.csv
│   ├── SPY_3m_intraday.csv
│   ├── SPY_5m_intraday.csv
│   ├── SPY_15m_intraday.csv
│   └── SPY_daily.csv
├── sim/                           # LLM 模拟盘
│   ├── env.py                     #   v1 逐 bar 撮合环境 + 数据加载
│   ├── exchange.py                #   v2 交易所：市价/限价/止损单、改单撤单、加仓减仓反手、OCO
│   ├── tools.py                   #   v2 tool-call 工具定义与执行（get_bars/place_order/modify_order/...）
│   ├── prompt.py                  #   v1 提示词 / 决策解析 / 复盘提示词
│   ├── prompt_agent.py            #   v2 agent 提示词
│   ├── metrics.py                 #   绩效指标（胜率、盈亏比、夏普率等）
│   └── llm.py                     #   OpenAI 兼容客户端（标准库，支持 tools / tool_calls）
├── dashboard/
│   └── index.html                 # 实时看板前端（纯静态单文件，无外部依赖）
├── scripts/                       # 数据下载 / 合成 / 模拟盘 / 看板入口
│   ├── download_spy_1m.py
│   ├── download_spy_daily.py
│   ├── resample_spy.py
│   ├── run_sim.py                 #   v1 单日模拟盘（每根 bar 一次 JSON 决策，无工具调用）
│   ├── run_agent.py               #   v2 单日模拟盘：真正的 tool-call agent
│   ├── run_loop.py                #   经验回灌循环：反复重做同一交易日直到达标
│   ├── run_campaign.py            #   多日战役：逐交易日推进，经验跨日累计
│   ├── write_summary.py           #   用已有产物重新生成收盘复盘（不重跑交易）
│   └── serve_dashboard.py
├── tests/
│   └── test_env.py                # 撮合规则单元测试
├── runs/                          # 模拟盘运行产物（已 gitignore）
├── requirements.txt
├── .gitignore
└── README.md
```

## 环境要求

- Python 3.12+
- 长桥 OpenAPI 凭证（环境变量，已在你的机器上配置好）：
  - `LONGPORT_APP_KEY`
  - `LONGPORT_APP_SECRET`
  - `LONGPORT_ACCESS_TOKEN`
- 安装依赖：`python -m pip install -r requirements.txt`

## 脚本

### `scripts/download_spy_1m.py`

下载 SPY 的 1 分钟盘中 K 线（美东 09:30–15:59，不含盘前盘后），输出 `data/SPY_1m_intraday.csv`。

```powershell
python scripts/download_spy_1m.py
```

- 时间范围：长桥 1 分钟数据最早只到 **2023-12-01**，脚本从该日期下载到当前，全量覆盖写入。
- CSV 列：`datetime_et, datetime_utc, open, high, low, close, volume, turnover`
- 网络：默认走长桥国际站（`openapi.longportapp.com` / `openapi-quote.longportapp.com` / `openapi-trade.longportapp.com`）；
  若本机 `127.0.0.1:7897` 有代理在监听会自动使用。已设置的环境变量优先，不会被覆盖。

### `scripts/resample_spy.py`

把 1 分钟数据合成为 2 / 3 / 5 / 15 分钟盘中 K 线（纯标准库，无额外依赖）。

```powershell
python scripts/resample_spy.py
python scripts/resample_spy.py --timeframes 2 5 15      # 只合成部分周期
```

| 周期 | 输出文件 | K 线数 | 每个交易日根数（半日市） |
|---|---|---|---|
| 2 分钟 | `data/SPY_2m_intraday.csv` | 149,130 | 195（105） |
| 3 分钟 | `data/SPY_3m_intraday.csv` | 99,420 | 130（70） |
| 5 分钟 | `data/SPY_5m_intraday.csv` | 59,652 | 78（42） |
| 15 分钟 | `data/SPY_15m_intraday.csv` | 19,884 | 26（14） |

合成规则：
- 按交易日分别合成，时间桶从美东 09:30 对齐（如 5 分钟为 09:30、09:35 … 15:55），时间戳为桶起始时间。
- `open`=桶内第一根开盘，`high/low`=最高/最低，`close`=最后一根收盘，`volume/turnover`=求和；列与 1 分钟数据一致。
- 缺失的分钟不补（个别交易日缺 15:30），所在时间桶用其余分钟正常合成。

> 更新 1 分钟数据后，重新运行 `python scripts/resample_spy.py` 即可刷新全部周期。

### `scripts/download_spy_daily.py`

下载 SPY 日线（2020 年至今）到 `data/SPY_daily.csv`，作为模拟盘“前 5 个交易日”的背景数据。运行一次即可。

```powershell
python scripts/download_spy_daily.py
```

## LLM 模拟盘

`scripts/run_sim.py` 把单个交易日的 K 线**逐根**推给 LLM agent（默认 3 分钟周期），agent 在 SMC + 价格行为框架下自主决策（方向、手数、止损止盈、市价/限价），收盘后由同一模型写复盘，然后进程退出。

```powershell
python scripts/run_sim.py --date 2023-12-01                 # 默认 3 分钟、$10,000、qwen4-35b-a3b
python scripts/run_sim.py --date 2023-12-01 --timeframe 5   # 换周期（数据需已合成）
python -m unittest discover -s tests                        # 撮合规则单测
```

模型接入：不依赖任何 agent 框架，用标准库直接调用 OpenAI 兼容接口 `/chat/completions`；地址/key 读取 `~/.config/opencode/opencode.json` 里的 `llama` provider，可用 `SIM_LLM_BASE_URL` / `SIM_LLM_API_KEY` / `SIM_LLM_MODEL` 覆盖。每步都是无状态的单轮调用（系统提示 + 当日静态信息作为固定前缀），agent 不能读文件、不能访问未来数据。

### 模拟撮合规则（`sim/env.py`）

- 第 t 根收盘后 agent 决策，**第 t+1 根生效**；同一时间只有一个持仓、一个挂单，不能加仓/反手。
- **市价单** `buy` / `sell`：下一根开盘成交，买 +0.01 / 卖 -0.01 滑点。
- **限价单** `buy_limit` / `sell_limit`：当日有效；买单 `low <= limit` 成交于 `min(limit, open)`，卖单 `high >= limit` 成交于 `max(limit, open)`；未成交收盘自动撤销。
- **止损/止盈** `stop_loss` / `take_profit`：随开仓附带（OCO），从开仓的**下一根**起生效；止损按不利滑点成交，止盈按限价成交；同一根内都触发时**止损优先**。
- `close` 下一根开盘平仓；`modify` 改保护单；`cancel` 撤限价单；`hold` 观望。非法指令会被拒绝并在下一根把原因反馈给 agent。
- 手续费：每次成交 `max($1, $0.005/股)`；购买力：开仓名义金额 ≤ 2 × 当前权益。
- 收盘（15:59）未平持仓按收盘价 ± 滑点强平，不隔夜。

### 产物（`runs/<date>_<tf>m_<model>/`）

| 文件 | 内容 |
|---|---|
| `decisions.jsonl` | 每根 K 线：行情、账户、提示词、原始回复、推理、决策、环境反馈、耗时与 token |
| `trades.csv` | 成交明细（方向、数量、进出场时间/价格、平仓原因、净盈亏） |
| `equity.csv` | 逐根 K 线权益曲线 |
| `summary.md` | 收盘后 agent 自写的复盘 |
| `meta.json` | 参数、指标、token 用量、耗时 |

> 复盘由推理模型生成，会先消耗大量 reasoning token；提示词已限制篇幅（约 1200~1800 字），`max_tokens` 给到 16384。若 `summary.md` 被截断，可用 `python scripts/write_summary.py --run runs/<dir>` 只重新生成复盘，不重跑交易。

## v2：tool-call agent（`scripts/run_agent.py`）

v1 的 agent 每根 bar 只能返回一个 JSON 指令（`run_sim.py`）；v2 改成真正的 function calling：每根 bar 收盘后 agent 在一个多轮工具循环里自主决策，直到它不再调用工具为止（上限 `--max-tool-steps`，默认 8 轮）。

```powershell
python scripts/run_agent.py --date 2023-12-01
python scripts/run_agent.py --date 2023-12-01 --experience-file runs/..._loop/experience.md
```

可用工具（`sim/tools.py`）：

| 工具 | 作用 |
|---|---|
| `get_bars(timeframe, count, offset)` | 查询 1m/3m/5m/15m 已完成 K 线（按当前时刻严格截断，不含未来） |
| `place_order(order_type, side, qty, price?, stop_loss?, take_profit?, reduce_only?, reason)` | 市价/限价/止损单；开仓单可附带 OCO 止损止盈；`reduce_only` 用于止损、分批止盈 |
| `modify_order(order_id, price?, qty?)` | 改未成交挂单的价格/数量 |
| `cancel_order(order_id)` / `cancel_all()` | 撤单（OCO 同组一并撤） |
| `close_position(qty?, reason)` | 市价平全部或部分持仓 |
| `get_state()` | 查看账户、持仓、全部挂单 |

交易所规则（`sim/exchange.py`，与 v1 的关键区别）：
- **净头寸制**：同向成交加仓摊均价，反向成交先平仓、剩余反手；可自由加仓、分批减仓、分批止盈、反手。
- 订单：`market`（下一根开盘 ±0.01 滑点）、`limit`（限价，跳空穿越按更优开盘价）、`stop`（触及触发价后按市价 + 滑点，可做止损或突破入场）。
- 保护单：开仓附带 `stop_loss/take_profit` 成交后生成 OCO（一腿成交/撤销另一腿自动撤），从成交的下一根起生效；也可手动下 `reduce_only` 的 stop / limit 单。同一根内止损优先。
- 挂单可随时 `modify_order` / `cancel_order`；全部当日有效，15:59 未成交自动撤销、持仓按收盘价 ±0.01 强平。
- 购买力：净头寸名义金额 + 在途开仓挂单名义金额 ≤ 2 × 权益；手续费每次成交 max($1, $0.005/股)。
- 每笔减仓记一条成交记录（`trades.csv`），手续费按股数分摊到各笔。
- **三档仓位**：以购买力上限（2 × 权益）为 100%，agent 只能选 30%（试探/普通）/ 50%（较好信号）/ 100%（A+ 高把握机会，用满上限）；股数 = floor(档位 × 购买力上限 ÷ 参考价)，账户区块每根 K 线给出三档股数与剩余可开股数；按档位止损风险超权益 2% 时降一档。
- **运行中实时成交**：每笔平仓发生后立即原子重写 `trades.csv`；看板 K 线图的交易标记在运行中也能同时显示开仓（含限价/stop 挂单被动成交）与平仓（含止损/止盈），不再等收盘。
- **被动成交通知**：被行情触发的挂单成交（止损、止盈、分批减仓、入场限价/止损单成交）及其 OCO 联动撤销、自动生成保护单等，会在下一根 K 线以 **⚠️【被动成交通知】** 置顶注入 agent 提示词（含成交价、数量、本笔净盈亏、当前持仓/挂单变化），`decisions.jsonl` 的 `notices` 字段同步记录，看板决策卡片上以 ⚡ 行展示。

产物与 v1 相同（`runs/<date>_<tf>m_<model>_agent/`），看板直接支持：`decisions.jsonl` 里含完整工具调用记录（前端“工具调用”可展开），`state.orders` 展示全部挂单。规则单测：`tests/test_exchange.py`（`python -m unittest discover -s tests`）。

## 多日战役（`scripts/run_campaign.py`）

从 `--start` 起逐交易日推进（周末/休市按本地数据自动跳过）：每天内循环“注入累计心得跑一轮 → 复盘 → 提炼并与累计心得融合”，**达标或无交易（空仓）**才进入下一交易日；心得 `experience.md` 跨日累计，昨日盘后的领悟第二天开盘即生效。用满 `--max-attempts` 仍未达标则记录后进入下一天。

经验不是分点规则，而是一段 **“悟道”式心得**：默认浅近文言（`--lessons-style wenyan`，2~5 句、50~140 字，如“势顺则持，势败则走；止损既定，勿数移之；手闲则妄动，妄动则损”），也可选现代汉语第一人称（`--lessons-style wudao`）。每轮把已有心得与本次复盘**融成一段新心得**：点透反复栽跟头的病根与对治之道，而非罗列操作手册；注入 agent 时位于系统提示词的“# 悟道”区块。

```powershell
python scripts/run_campaign.py --start 2023-12-02 --days 5 --max-attempts 15
# 默认目标：空仓 或（胜率 ≥ 65% 且 盈亏比 ≥ 1.5；只有盈利单无亏损单视为满足）
# 可选：--lessons-style wudao
```

产物：每次尝试仍是 `runs/<date>_<tf>m_<model>_agent_aNN/`（看板可选看）；战役目录 `runs/_campaign_<tf>m_<model>_agent/` 下有 `experience.md`、`lessons_<date>_aNN.md`、`progress.json`、`campaign_summary.md`。

每日背景新增 **昨日关键位（流动性参考位）**：PDO/PDH/PDL/PDC、昨日振幅与成交量，并提示 PDH/PDL 流动性池、PDO/PDC 跳空回补、昨日 15 分钟摆动高低点。

## 经验回灌循环（`scripts/run_loop.py`）

把同一交易日反复重做：每次收盘后让模型把复盘悟成一段心得，注入下一次模拟盘的系统提示词，直到达标或达到最大尝试次数。

```powershell
python scripts/run_loop.py --date 2023-12-01 --agent --max-attempts 15
# 可选：--min-win-rate 65 --min-payoff 1.5 --lessons-style wenyan|wudao
```

达标条件：
- 空仓（0 笔平仓）视为达标；否则 胜率 ≥ `--min-win-rate`（默认 65%）且 盈亏比（平均盈利 / 平均亏损，按净盈亏）≥ `--min-payoff`（默认 1.5，只有盈利单无亏损单视为满足）；`--min-trades` 默认 0 不限笔数。

机制：
- 每次尝试是一次完整的 `run_agent.py`（`--agent`）或 `run_sim.py`，输出到 `runs/<date>_<tf>m_<model>_agent_aNN/`，看板可直接回看。已存在的 `_aNN` 会被复用，支持断点续跑。
- 复盘 → 心得由“交易教练”提示词完成：融成一段 2~5 句的悟道式心得（默认浅近文言，禁止编号/列表/小标题），**禁止写入具体价位、具体时点行情等事后信息**，不设精确阈值；仓位三档由系统规定，不在心得里复述。
  - 注意：在同一个交易日上反复迭代本质上仍是对这一天的过拟合；`run_campaign.py` 的跨日战役才是更接近实盘的检验方式。
- 循环产物在 `runs/..._agent_loop/`：`experience.md`（当前累计心得）、`lessons_aNN.md`（每次提炼的教训）、`progress.json`、`loop_summary.md`（进度表）。

## 实时看板

`scripts/serve_dashboard.py` 是一个只读的本地 HTTP 服务：浏览器通过 **SSE 订阅** `runs/` 下产物文件的变化并实时刷新，**不修改、不阻塞、不依赖** `run_sim.py`，模拟盘跑不跑、重启与否都不受影响。

```powershell
python scripts/serve_dashboard.py                 # 默认 http://127.0.0.1:8787
python scripts/serve_dashboard.py --port 9000
```

打开 `http://127.0.0.1:8787` 即可看到：

- 顶部：运行选择（运行中优先）、订阅状态、进度（第几根 / 共几根）
- KPI：权益、净盈亏、买入持有基准、现金、持仓（含止损止盈与浮盈）、交易数/胜率、**盈亏比**（平均盈利 / 平均亏损）、**夏普率**（逐 bar 权益收益率年化：`mean/std × sqrt(252 × 每日bar数)`，无风险利率取 0）、最大回撤、手续费；运行中或旧版 `meta.json` 缺字段时由前端即时计算
- 3 分钟 K 线图（Canvas 手绘，无外部 CDN）：蜡烛 + 成交量、持仓/挂单的止损止盈虚线、开平仓标记、最后价线、鼠标悬停明细
- 决策流：逐根实时推送，hold 折叠为一行；开平仓/挂单/改单/撤单展开显示理由、环境反馈，思考过程可展开
- 权益曲线、成交明细（收盘后 `trades.csv`）、收盘复盘（`summary.md` 渲染）

接口：`GET /api/runs`、`GET /api/run/<name>/snapshot`、`GET /api/run/<name>/stream`（SSE，`event: state`，文件变化即推送，10 秒心跳保活）。

> 说明：运行中的 `run_sim.py` 只在每根 K 线决策后追加写 `decisions.jsonl`，看板只读该文件并容忍半行 JSON，因此不需要改动或重启后端。
