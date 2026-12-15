# webull-paper-lab：美股多策略模拟盘

> **English summary.** A local paper-trading lab for US stocks. It takes real-time market data from the Webull Hong Kong OpenAPI, fills orders in NautilusTrader's simulated execution, and runs 39 rule-based strategy agents side by side, each with $100k of virtual money. It also includes backtests, a read-only dashboard, an optional news explainer (Google Gemini), and small research scripts that use public data. This code **cannot place real orders**. It is for research and education only and is not investment advice. Detailed docs are in Chinese: [quant/README.md](quant/README.md).

这个项目用 Webull 香港 OpenAPI 的实时行情，在自己电脑上同时跑几十个策略 agent 的**模拟盘**。每个 agent 用 10 万美元虚拟资金。

下单、成交、记账全部在本机完成，**不会、也无法向券商下单**。

## 能做什么

- **多 agent 模拟盘**：一共 39 个 agent，每个 agent 是一套简单规则，例如：
  - 买入持有、动量轮动、趋势跟随；
  - 逆波动加权、波动率管理、低波动选股；
  - RSI 回调、日内均值回归、开盘区间突破。

  agent 按行业分组（AI/半导体、医疗、金融、能源、消费、工业、行业 ETF），每组都和"同一批股票等权一直持有"的基准比较。agent 写在 `quant/agents.toml` 里，增删改都不用动代码。策略参数取自公开研究，没有用本地回测去挑参数。
- **回测**：同一套 agent 可以用 5 年日线和 180 天分钟线回测，还能加高成本、让信号晚一根 K 线成交，做压力测试。
- **守护进程**：每个交易日美东 09:15 自动启动，16:20 停止。如果电脑开机晚了，日线 agent 会补做漏掉的收盘决定。
- **仪表盘**：一个本机只读网页，显示排行榜、净值曲线、持仓、成交和"策略 vs 同组基准"。
- **新闻解释员**（可选）：大盘或个股出现异动时，用 Google Gemini 搜新闻，解释已经发生的涨跌并给出处。它不预测，也不给买卖建议。
- **研究脚本**（`research/`）：用公开数据做的小研究，例如：
  - 股价涨跌和公司利润、营收增长的关系，用的是 SEC 财报数据；
  - 一周的涨跌能不能预测之后 3 个月或 1 年；
  - 自己买成分股和直接买基金的成本对比。

## 安全设计：代码层面无法下单

| 层 | 做法 |
|---|---|
| 券商侧 | API key 只开"行情"权限 |
| 导入拦截 | 运行时禁止导入 Webull SDK 的交易模块 |
| 路径白名单 | 每个请求在签名前检查路径，只放行 K 线、快照和 token 相关的路径 |
| 静态扫描测试 | 代码里出现交易模块或 `/trading/` 路径，或者在两个指定文件之外读取 key，测试就失败 |

key 只从环境变量读取，不打印，也不写进文件。

## 快速开始

需要准备：

- **Python 3.13–3.15**（作者用 3.14）。
  - `requirements.txt` 固定了 NautilusTrader 2.0.0rc10。
  - 它在 PyPI 上有这几种现成安装包：Apple 芯片的 Mac、Linux（x86_64 或 ARM，glibc 2.34 及以上）、Windows 64 位。
  - **没有 Intel 芯片 Mac 的安装包。**
- **Webull 香港 OpenAPI 的 App Key 和 Secret**：自己在 Webull 开发者后台申请，只勾选行情权限，并开通美股行情权益。
- 可选：**Google Gemini API key**，新闻解释员会用到。

```bash
cd quant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q                       # 离线测试，不联网，不需要 key

export WEBULL_APP_KEY=...                           # 用你自己的 key，不要提交到仓库
export WEBULL_APP_SECRET=...
.venv/bin/python scripts/check_market_data.py       # 只读拉一次行情，确认权限
.venv/bin/python scripts/download_history.py        # 下载日线 5 年 + 分钟线 180 天到 data/
.venv/bin/python scripts/backtest_agents.py         # 回测所有 agent，输出排行榜
.venv/bin/python scripts/run_agents_paper.py        # 手动跑一次模拟盘，Ctrl-C 停止
.venv/bin/python scripts/dashboard.py --book main   # 另开终端：本机仪表盘 http://127.0.0.1:8780
```

更详细的说明在 [quant/README.md](quant/README.md)，包括每个 agent 的规则、数据口径、回测结果和守护进程的安装方法。

研究脚本：
- 要先用上面的命令把日线下载到本地。
- SEC 规定请求要带联系方式，所以 `research/fetch_sec_fundamentals.py` 要先设置环境变量 `SEC_USER_AGENT="你的名字 你的邮箱"`。

## 目录

```
quant/
  wbquant/        核心代码：行情接入、安全护栏、模拟执行端、虚拟账本、策略 agent、新闻解释员
  scripts/        入口：检查行情、下载历史、回测、模拟盘、守护进程、仪表盘、排行榜
  tests/          离线测试（105 个）
  agents*.toml    agent 配置
research/         用公开数据做的小研究脚本
```

## 仓库里没有的东西

- 行情数据、模拟盘账本、新闻解释结果、研究输出：行情数据请用你自己的 key 下载。
- 任何 key 和 token。
- 作者自用的真实下单界面。

## 目前的限制

- 守护进程和仪表盘的"开机自动运行"目前只支持 macOS（launchd）。在其他系统上，可以手动运行 `run_agents_paper.py`。
- 只做美股常规交易时段。Webull 分钟线最多回溯 180 天，每次请求最多 1200 根。
- 模拟成交按最新 1 分钟收盘价加固定成本计算，和真实成交会有差距。
- 部分研究只用了现在的指数成分股，有幸存者偏差（已经退市或被剔除的公司没算进去）。

## 声明

本项目仅用于研究和学习，不构成投资建议。回测和模拟盘结果不代表未来收益。使用 Webull OpenAPI 请遵守 Webull 的服务条款。

## 许可证

[MIT](LICENSE)
