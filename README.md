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
│   └── SPY_15m_intraday.csv
├── scripts/                       # 数据下载 / 合成脚本
│   ├── download_spy_1m.py
│   └── resample_spy.py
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
