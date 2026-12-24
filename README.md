# BarLoop

> 让 LLM 在逐根 K 线的回放里交易、复盘、进化。
> An LLM intraday trading agent with bar-by-bar replay, tool-call execution, daily strategy revision and an auditable chat dashboard.

BarLoop 把一个 OpenAI 兼容的对话模型放进确定性的日内模拟撮合环境：每根 K 线收盘后，模型通过 function calling 下单、改单、撤单、平仓；收盘后撰写复盘，并据此修订下一轮执行的完整策略。多日战役（campaign）让策略跨交易日演化，实时看板把完整的决策对话、K 线、权益曲线和复盘展示出来。

> 仅供研究与教育用途，不构成投资建议；不连接券商实盘，不保证任何收益。历史回测（尤其是同一天反复重放）存在过拟合风险。

## 特性

- **逐 bar 无未来函数**：第 t 根收盘决策，最早第 t+1 根成交；行情、账户、指标均由本地 CSV 回放给出。
- **Tool-call 交易代理**：`place_order` / `modify_order` / `cancel_order` / `cancel_all` / `close_position` / `get_bars` / `get_state`，支持市价、限价、止损、OCO 保护单、加仓/减仓/反手与三档仓位风控。
- **真实撮合细节**：滑点、手续费、跳空成交、同根止损优先、收盘强平、购买力校验。
- **连续会话与策略修订**：同一交易日内维护连续会话，上下文超预算时整轮裁剪历史；收盘后模型基于本轮策略、成交、工具回执与复盘，写出下一版可执行策略，跨日传递。
- **多日战役与单日循环**：`run_campaign.py` 逐交易日推进策略；`run_loop.py` 可在同一天反复重试。
- **实时看板**：单文件前端（TradingView Lightweight Charts + 原生 JS），SSE 推送决策对话、K 线、成交、权益曲线、上下文占用与收盘复盘。
- **零框架依赖**：模拟盘与看板只用 Python 标准库；第三方依赖仅数据下载所需的长桥 SDK 为可选。

## 目录结构

```
bar-loop/
├── data/                          # 行情 CSV（不入库；由下载脚本生成或自行提供）
├── sim/
│   ├── config.py                  # 项目路径与 .env 加载
│   ├── llm.py                     # OpenAI 兼容 /chat/completions 客户端（标准库）
│   ├── env.py                     # v1 逐 bar 撮合环境 + 数据加载
│   ├── exchange.py                # v2 交易所：市价/限价/止损单、OCO、净头寸、购买力
│   ├── tools.py                   # v2 工具 schema 与执行
│   ├── prompt.py                  # v1 提示词 / 决策解析 / 复盘提示词 / 旧版心得提示词
│   ├── prompt_agent.py            # v2 agent 系统提示词与初始策略
│   ├── strategy.py                # 收盘后策略修订器
│   └── metrics.py                 # 绩效指标（胜率、盈亏比、夏普率等）
├── scripts/
│   ├── download_spy_1m.py         # 下载 SPY 1m 盘中 K 线（长桥）
│   ├── download_spy_daily.py      # 下载 SPY 日线（长桥）
│   ├── resample_spy.py            # 合成 2/3/5/15 分钟 K 线
│   ├── run_agent.py               # v2 单日 tool-call agent 模拟盘
│   ├── run_campaign.py            # 多日策略修订战役
│   ├── run_loop.py                # 单日反复重试循环
│   ├── run_sim.py                 # v1 单日 JSON 决策模拟盘（旧版）
│   ├── write_summary.py           # 用已有产物重新生成收盘复盘
│   └── serve_dashboard.py         # 本地只读看板服务
├── dashboard/index.html           # 实时看板前端（内嵌 Lightweight Charts，Apache-2.0）
├── tests/                         # 单元测试（纯标准库 unittest）
├── .env.example                   # 环境变量模板
├── LICENSE
└── requirements.txt
```

## 快速开始

环境要求：Python 3.12+。

1. 安装依赖（只有下载行情数据时才需要长桥 SDK；只跑模拟盘可跳过）：

   ```powershell
   python -m pip install -r requirements.txt
   ```

2. 配置环境变量：复制 `.env.example` 为 `.env` 并填入你的 LLM 接口信息（也可以直接导出同名环境变量，环境变量优先于 `.env`）。

   | 变量 | 说明 |
   |---|---|
   | `SIM_LLM_BASE_URL` | OpenAI 兼容 API 地址，如 `https://api.openai.com/v1`（也兼容 `OPENAI_BASE_URL`） |
   | `SIM_LLM_API_KEY` | API Key（本地免鉴权服务可留空，也兼容 `OPENAI_API_KEY`） |
   | `SIM_LLM_MODEL` | 模型 ID，默认 `gpt-4o-mini` |
   | `SIM_LLM_PROVIDER` | 可选的 provider 标签，用于运行目录命名与 `provider/model` 写法，默认 `openai` |
   | `SIM_CONTEXT_LIMIT` | 模型上下文窗口（tokens），默认 `128000` |
   | `LONGPORT_APP_KEY` / `LONGPORT_APP_SECRET` / `LONGPORT_ACCESS_TOKEN` | 长桥 OpenAPI 凭证，仅下载脚本需要 |
   | `HTTPS_PROXY` / `HTTP_PROXY` | 可选的网络代理（按需自行设置） |

   `.env` 已在 `.gitignore` 中，请勿提交任何真实密钥。

3. 准备数据（二选一）：

   - 用长桥下载（`LONGPORT_*` 凭证通过环境变量或 `.env` 提供）：

     ```powershell
     python scripts/download_spy_daily.py                     # data/SPY_daily.csv
     python scripts/download_spy_1m.py                        # data/SPY_1m_intraday.csv
     python scripts/resample_spy.py                           # 合成 2/3/5/15 分钟
     ```

   - 或自行准备同格式 CSV（均为美东时间、盘中）：

     - `data/SPY_1m_intraday.csv`：`datetime_et, datetime_utc, open, high, low, close, volume, turnover`
     - `data/SPY_<tf>m_intraday.csv`：同上，`tf ∈ {2,3,5,15}`（`SPY_1m_intraday.csv` 也直接作为 1 分钟数据）
     - `data/SPY_daily.csv`：`date, open, high, low, close, volume, turnover`，用于提供“前几个交易日”的背景

4. 跑一天的模拟盘：

   ```powershell
   python scripts/run_agent.py --date 2023-12-04
   ```

5. 打开看板（另开一个终端）：

   ```powershell
   python scripts/serve_dashboard.py                        # http://127.0.0.1:8787
   ```

6. 运行测试：

   ```powershell
   python -m unittest discover -s tests
   ```

## 数据脚本

- `scripts/download_spy_1m.py`：下载长桥可提供的最早日期（2023-12-01）至今的 SPY 1 分钟盘中 K 线（美东 09:30–15:59），2 天一个窗口分页拉取并原子写入 `data/SPY_1m_intraday.csv`。长桥 1 分钟数据最早只到 2023-12-01。
- `scripts/download_spy_daily.py`：下载 SPY 日线（默认 2020-01-01 至今）到 `data/SPY_daily.csv`。
- `scripts/resample_spy.py`：把 1 分钟数据合成为 2 / 3 / 5 / 15 分钟 K 线。按交易日分别合成，时间桶从美东 09:30 对齐，时间戳为桶起始时间；`open` 取首根开盘、`high/low` 取极值、`close` 取末根收盘、`volume/turnover` 求和，缺失分钟不补。

  ```powershell
  python scripts/resample_spy.py
  python scripts/resample_spy.py --timeframes 2 5 15      # 只合成部分周期
  ```

## 模拟盘：v2 tool-call agent（`scripts/run_agent.py`）

在同一交易日维护一条连续的 function-calling 会话。系统提示词只保留：两句话说明当前 K 线是唯一推送内容（其余用 `get_state` / `get_bars` 自查）、当前策略正文（修订器只输出恒常规则，不带「下一轮策略」「沿用/修改」等标题和注解）、两句话的交易与风控规则，以及昨日/历史背景。每根 K 线收盘后追加的 user 消息**只有当前 K 线本身**（时间、开高低收、成交量）。账户与持仓、挂单、购买力、被动成交通知由 agent 每根先调用 `get_state` 自查，历史与更大周期结构用 `get_bars` 查询。assistant 可调用多个工具，tool 回执用 `tool_call_id` 对应；下一根继续已有会话。每根最多 `--max-tool-steps` 轮响应（默认 8，代码强制）；上下文接近预算时按完整行情轮次移出最早历史，保留系统提示与本根工具链。模型必须通过工具下单，不能读文件，也拿不到未来数据。

```powershell
python scripts/run_agent.py --date 2023-12-04
python scripts/run_agent.py --date 2023-12-04 --timeframe 5 --model gpt-4o-mini
python scripts/run_agent.py --date 2023-12-04 --experience-file runs/_campaign_3m_xxx_agent/experience.md
```

常用参数：`--date`（必填）、`--timeframe`（默认 3）、`--model`、`--capital`（默认 10000）、`--max-tool-steps`（默认 8）、`--recent`（默认 20）、`--out`、`--experience-file`、`--no-summary`。

### 工具（`sim/tools.py`）

| 工具 | 作用 |
|---|---|
| `get_bars(timeframe, count, offset)` | 查询 1m/3m/5m/15m 已完成 K 线（严格截止当前时刻） |
| `place_order(order_type, side, qty, price?, stop_loss?, take_profit?, reduce_only?, reason)` | 市价/限价/止损单；开仓单可附带 OCO 止损止盈；`reduce_only` 用于止损、分批止盈 |
| `modify_order(order_id, price?, qty?)` | 修改未成交挂单的价格/数量 |
| `cancel_order(order_id)` / `cancel_all()` | 撤单（OCO 同组一并撤） |
| `close_position(qty?, reason)` | 市价平掉全部或部分持仓 |
| `get_state()` | 查看账户、持仓、全部挂单、购买力与本根 K 线的被动成交通知（每根应先调用） |

### 撮合规则（`sim/exchange.py`）

- **净头寸制**：同向成交加仓摊薄均价，反向成交先平仓、剩余部分反手开新仓；可自由加仓、分批减仓、分批止盈、反手。
- **订单类型**：`market` 下一根开盘成交（买 +0.01 / 卖 −0.01 滑点）；`limit` 按限价或更优开盘价成交；`stop` 触发后按触发价（跳空时按更差开盘价）加不利滑点成交。
- **保护单**：开仓附带 `stop_loss/take_profit` 成交后生成 OCO（一腿成交或撤销后另一腿自动撤），从成交的下一根起生效；同一根内止损优先。原持仓全平或反手时，原有的只减仓挂单自动撤销；反手只为新仓生成保护单。
- **当日有效**：15:59 未成交挂单全部撤销，未平持仓按收盘价 ±0.01 强平，不允许隔夜。
- **手续费**：每次成交 `max($1, $0.005 × 股数)`；每笔减仓单独记一条成交并分摊手续费。
- **购买力**：净头寸名义金额 + 在途开仓挂单名义金额 ≤ 2 × 当前权益。
- **三档仓位**：以购买力上限（2 × 权益）为 100%，可选 30% / 50% / 100% 作为该方向总敞口目标；股数向下取整并扣除同向已有持仓/挂单。按档位计算的止损风险超过权益 2% 时逐档降级，最低档仍超标则放弃或减量。
- **被动成交通知**：挂单/止损/止盈被行情触发、OCO 联动撤销、自动生成保护单等，会随 `get_state` 工具结果返回给 agent，并记录到 `decisions.jsonl` 的 `notices` 字段与 `chat.jsonl` 的展示元数据中（不占用逐 bar 的 user 消息）。

## 多日战役：策略修订闭环（`scripts/run_campaign.py`）

从 `--start` 起逐交易日推进，每个交易日最多尝试 `--max-attempts` 次：

1. 用当前策略 `experience.md`（首轮为内置 `INITIAL_STRATEGY`）跑一轮 `run_agent.py`，实际执行的版本保存为 `experience_in.md`。
2. 收盘后模型读取该版本策略、成交明细、工具回执、风险收益指标和收盘复盘，写出完整的下一版策略正文（只写恒常成立的条件、动作和失效条件，不带标题或「沿用/修改」注解；证据不足时允许保留原版；写入与注入时也会自动清理这类格式残留）。
3. 达标（空仓，或胜率 ≥ `--min-win-rate` 且 盈亏比 ≥ `--min-payoff`）则进入下一交易日；用满尝试次数也会推进。策略通过 `experience.md` 跨日传递，每个版本另存为 `lessons_<date>_aNN.md`。

```powershell
python scripts/run_campaign.py --start 2023-12-04 --days 5 --max-attempts 15
```

- 默认目标：空仓 或（胜率 ≥ 65% 且 盈亏比 ≥ 1.5；无亏损单且至少一笔盈利单视为满足）。
- 默认文风 `--lessons-style strategy`（现代汉语分条执行规则）；兼容 `wenyan`（浅近文言）与 `wudao`（现代汉语第一人称心得）。指定 `strategy` 时若旧策略是文言/心得体，修订器会先改写为现代汉语规则再修订。
- 产物在 `runs/_campaign_<tf>m_<model>_agent/`：`experience.md`、`lessons_<date>_aNN.md`、`progress.json`、`campaign_summary.md`。
- 已有 `_aNN` 运行（同时存在 `meta.json` 与 `summary.md`）会被复用，支持断点续跑；续跑沿用同一战役目录中的 `experience.md`，想从内置初始策略重新开始请换 `--out` 或删除旧战役目录。

策略修订器位于 `sim/strategy.py`。系统层的交易规则、仓位限制、风控与工具协议固定写在系统提示词里，不随策略变化。

## 单日循环（`scripts/run_loop.py`）

把同一交易日反复重做，每次收盘后修订策略并注入下一次，直到达标或达到最大尝试次数。

```powershell
python scripts/run_loop.py --date 2023-12-04 --agent --max-attempts 15
```

- `--agent` 使用 v2 `run_agent.py` 与同一策略修订器；不加 `--agent` 时走旧版 v1 `run_sim.py`（JSON 决策 + 悟道式心得）。
- 达标条件：空仓，或 胜率 ≥ `--min-win-rate` 且 盈亏比 ≥ `--min-payoff`；`--min-trades` 可限制最少平仓笔数。
- 产物在 `runs/<date>_<tf>m_<model>_agent_loop/`（或 v1 去掉 `_agent`）：`experience.md`、`lessons_aNN.md`、`progress.json`、`loop_summary.md`。
- 注意：同一天反复迭代本质上仍是对这一天的过拟合；跨日战役才是更接近实盘的检验方式。

## 旧版：v1 JSON 决策模拟盘（`scripts/run_sim.py`）

最早的版本每根 K 线只让模型返回一个 JSON 指令（`buy/sell/buy_limit/sell_limit/close/modify/cancel/hold`），无工具调用、同一时间只有一个持仓和一个挂单。保留它用于对照与复现历史实验：

```powershell
python scripts/run_sim.py --date 2023-12-04
```

规则见 `sim/env.py` 顶部注释。

## 运行产物（`runs/`，已 gitignore）

| 文件 | 内容 |
|---|---|
| `chat.jsonl` | v2 完整对话流：system（含本轮策略）/ user 当前 K 线 / assistant（含 tool_calls、reasoning）/ tool 回执 / event，看板实时追加渲染 |
| `decisions.jsonl` | 每根 K 线：行情、状态、本轮 user 消息、原始回复、推理、工具调用、决策、环境反馈、被动成交通知、耗时与 token |
| `trades.csv` | 成交明细（方向、数量、进出场时间/价格、平仓原因、止损止盈、手续费、净盈亏）；运行中实时重写 |
| `equity.csv` | 逐根 K 线权益曲线 |
| `experience_in.md` | 本轮实际执行的策略版本 |
| `summary.md` | 收盘后模型自写的复盘 |
| `meta.json` | 参数、指标、token 用量、耗时、上下文预算 |

若 `summary.md` 被截断，可用 `python scripts/write_summary.py --run runs/<dir>` 只重新生成复盘，不重跑交易。

## 实时看板（`scripts/serve_dashboard.py`）

只读的本地 HTTP 服务：浏览器通过 SSE 订阅 `runs/` 下产物文件变化并实时刷新，不修改、不阻塞模拟盘进程。

```powershell
python scripts/serve_dashboard.py                 # 默认 http://127.0.0.1:8787
python scripts/serve_dashboard.py --port 9000
```

打开页面后可看到：

- 顶部：运行选择（运行中优先）、连接状态、上下文占用与运行详情弹层
- KPI：权益、净盈亏、买入持有基准、现金、持仓、交易数/胜率、盈亏比、夏普率、最大回撤、手续费
- K 线图：K 线数据直接从本地 `data/SPY_<tf>m_intraday.csv` 读取，**不依赖 agent 首根决策**，运行一开始就显示第一根；之后按「已决策根数 + 1」逐根揭示（不会提前画出全天），叠加持仓/挂单的止损止盈线、开平仓标记与盈亏比矩形，支持时间轴缩放/全览
- 决策对话：按时间顺序展示系统、行情、助手调用与工具回执，可展开原始内容、参数、思考过程与被动成交；查看历史时保留阅读位置
- 权益曲线、成交明细、收盘复盘（Markdown 渲染）

接口：`GET /api/runs`、`GET /api/run/<name>/snapshot`、`GET /api/run/<name>/stream`（SSE，`event: state`）。

## 测试

```powershell
python -m unittest discover -s tests
```

覆盖撮合规则（`tests/test_exchange.py`）、v1 环境（`tests/test_env.py`）、策略修订闭环与看板对话流（`tests/test_agent_loop.py`）以及 LLM 配置解析（`tests/test_llm.py`）。

## 免责声明

本项目仅用于研究、教学和工程演示：不构成任何投资建议或要约；不连接任何券商实盘账户；历史模拟结果不代表未来表现，且可能受到数据质量、滑点假设、模型记忆与过拟合的影响。使用本项目产生的一切后果由使用者自行承担。

## License

[MIT](LICENSE)。`dashboard/index.html` 内嵌的 TradingView Lightweight Charts 以 Apache-2.0 许可分发，许可全文保留在页面内的 `chart-license` 区块中。
