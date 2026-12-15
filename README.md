# webull-paper-lab：美股多策略模拟盘

用 Webull OpenAPI 的实时行情，在自己电脑上同时跑 39 个规则策略的**模拟盘**，每个策略 10 万美元虚拟资金。

**只模拟，不能下真单。** API key 只开行情权限，代码里也拦掉了所有交易接口。

A local paper-trading lab for US stocks using Webull OpenAPI market data. It cannot place real orders. Not investment advice.

## 有什么

- 39 个策略：买入持有、动量、趋势跟随、RSI 回调等，按行业分组，和同组的等权持有比较。
- 回测：5 年日线和 180 天分钟线。
- 本机网页仪表盘：排行榜、净值、持仓和成交。
- 可选：用 Gemini 解释大盘或个股的异动。
- `research/`：几个用公开数据做的小研究。

## 开始

需要 Python 3.13–3.15（没有 Intel Mac 的安装包），和一个只开行情权限的 Webull OpenAPI Key。

```bash
cd quant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export WEBULL_APP_KEY=... WEBULL_APP_SECRET=...      # 你自己的 key，不要提交到仓库
.venv/bin/python scripts/download_history.py         # 下载历史行情
.venv/bin/python scripts/backtest_agents.py          # 回测
.venv/bin/python scripts/run_agents_paper.py         # 跑模拟盘，Ctrl-C 停止
.venv/bin/python scripts/dashboard.py --book main    # 仪表盘 http://127.0.0.1:8780
```

详细说明见 [quant/README.md](quant/README.md)。

仅供研究和学习，不构成投资建议。MIT 许可。
