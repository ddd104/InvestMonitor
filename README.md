# Win11 本地投资信息监控

这是一个本地 Python 信息监控项目，用来抓取 RSS、GDELT 全球新闻、公司公告源，并生成事件分类、关注清单和摘要报告。

安全边界：

- 不接入券商交易。
- 不读取交易密码、验证码、交易 PIN。
- 不自动下单。
- 不输出“买入/卖出/目标价”等交易指令。
- 所有通知和报告都包含：“仅信息提醒，不是买卖建议，不自动交易。”
- API key、token、webhook URL 只从 `.env` 读取，不写死在代码里。

## 功能入口

```text
monitor.py             原有 RSS + 价格阈值提醒
news_scout.py          全球新闻雷达：GDELT DOC API + RSS
announcements.py       公司公告监控：RSS + SEC/A股/港股接口预留
macro_watch.py         宏观变量监控结构：FRED/World Bank/EIA 接口预留
analyzer.py            事件分类 + 产业链映射 + 股票池关联
scoring.py             high / medium / low 打分
digest.py              4 小时汇总 + 早报/晚报 Markdown
data/monitor.db        SQLite 数据库
reports/               Markdown 报告目录
```

## 安装依赖

安装 Python 3.10 或更高版本后，在项目目录运行：

```bat
py -3 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install -r requirements.txt
```

也可以直接双击对应的 `run_*.bat`，首次运行会自动创建 `.venv` 并安装依赖。

## 配置 .env

复制模板：

```bat
copy .env.example .env
```

通知渠道：

```env
NOTIFY_CHANNELS=telegram,feishu,dingtalk

TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=

FEISHU_WEBHOOK_URL=
FEISHU_SECRET=

DINGTALK_WEBHOOK_URL=
DINGTALK_SECRET=
```

后续扩展数据源的凭据也只放在 `.env`：

```env
NEWSAPI_KEY=
FINNHUB_API_KEY=
ALPHAVANTAGE_API_KEY=
FRED_API_KEY=
EIA_API_KEY=
TUSHARE_TOKEN=
SEC_USER_AGENT=
```

GDELT DOC API 不需要 API key。NewsAPI、Finnhub、Alpha Vantage、FRED、EIA、Tushare 当前已预留配置位，正式接入时仍应只从 `.env` 读取凭据。

## 配置 config.json

重点字段：

- `global_news_queries`：GDELT 全球新闻查询词。
- `global_news_rss_sources` / `rss_sources`：新闻 RSS 源。
- `announcement_sources`：公司公告 RSS 源。
- `event_keywords`：事件分类关键词。
- `theme_map_path`：产业链映射文件，默认 `theme_map.json`。
- `universe_path`：股票池文件，默认 `universe.csv`。
- `scoring`：事件重要性、来源可信度、优先级阈值。
- `schedules`：计划任务频率说明。

## 填写 universe.csv

格式：

```csv
symbol,name,exchange,industry,theme,aliases,keywords
NVDA,NVIDIA,NASDAQ,Semiconductors,ai_infrastructure;semiconductor_equipment,英伟达,gpu;ai chip;accelerator
```

字段说明：

- `symbol`：股票代码。
- `name`：公司名。
- `exchange`：交易所或市场。
- `industry`：行业。
- `theme`：主题，可用英文分号分隔多个。
- `aliases`：别名，可用英文分号分隔多个。
- `keywords`：文本匹配关键词，可用英文分号分隔多个。

生成的是“可关注股票清单”，不是交易建议，也不会触发自动交易。

## 填写 theme_map.json

`theme_map.json` 将事件类型映射到行业、主题和风险提示：

```json
{
  "events": {
    "export_control": {
      "industries": ["Semiconductors", "AI Infrastructure"],
      "themes": ["semiconductor_equipment", "ai_infrastructure"],
      "risk": "出口限制可能影响供应、订单确认和客户结构"
    }
  },
  "themes": {
    "ai_infrastructure": {
      "keywords": ["AI", "GPU", "data center"],
      "industries": ["Artificial Intelligence", "Cloud Infrastructure"],
      "risk": "AI 基础设施需求可能受资本开支节奏影响"
    }
  }
}
```

## 运行命令

```bat
run_news_scout.bat
run_announcements.bat
run_macro_watch.bat
run_digest.bat
```

调试日报但不发送通知：

```bat
run_digest.bat --type periodic --hours 24 --no-send
```

日志写入：

```text
logs/monitor.log
```

SQLite 数据库：

```text
data/monitor.db
```

数据库表：

- `articles`
- `events`
- `tickers`
- `alerts`
- `daily_reports`

## Win11 schtasks 设置

请根据你的实际路径替换 `F:\AI\InvestMonitor`。

每 30 分钟运行全球新闻雷达：

```bat
schtasks /Create /TN "InvestMonitor NewsScout" /TR "\"F:\AI\InvestMonitor\run_news_scout.bat\"" /SC MINUTE /MO 30 /F
```

每 60 分钟运行公司公告监控：

```bat
schtasks /Create /TN "InvestMonitor Announcements" /TR "\"F:\AI\InvestMonitor\run_announcements.bat\"" /SC MINUTE /MO 60 /F
```

每 4 小时运行摘要任务，并从 8:30 开始，因此会覆盖 8:30 早报和 20:30 晚报：

```bat
schtasks /Create /TN "InvestMonitor Digest" /TR "\"F:\AI\InvestMonitor\run_digest.bat\"" /SC HOURLY /MO 4 /ST 08:30 /F
```

可选：每天运行宏观变量结构任务：

```bat
schtasks /Create /TN "InvestMonitor MacroWatch" /TR "\"F:\AI\InvestMonitor\run_macro_watch.bat\"" /SC DAILY /ST 08:20 /F
```

查看、手动运行、删除任务：

```bat
schtasks /Query /TN "InvestMonitor NewsScout" /V /FO LIST
schtasks /Run /TN "InvestMonitor NewsScout"
schtasks /Delete /TN "InvestMonitor NewsScout" /F
```

## 优先级逻辑

- `high`：立即推送，通知包含来源链接、触发原因、相关行业、相关股票、风险和免责声明。
- `medium`：写入数据库，由 `digest.py` 每 4 小时汇总推送。
- `low`：只记录日志和数据库。

去重使用 SQLite 和 `state.json`，会记录已处理 URL、标题 hash、事件 hash。同一事件被多来源报道时会合并到同一个事件，减少重复刷屏。

## 受限制分析 Agent

`analysis_agent.py` 不是常驻运行器，也不由 Codex 常驻托管。新闻和公告脚本完成采集、规则过滤和打分后，只有 `high` / `medium` 优先级事件会写入 `latest_news_alerts.json`，再由本地 Python 子进程调用 `analysis_agent.py` 生成结构化 JSON，外层脚本负责通过 Telegram 推送分析结果。

- 可关注行业清单
- 国内可关注股票清单，股票只能来自 `universe.csv`
- 当前关注股票中的风险股票与风险等级
- 每个股票的匹配原因、证据链接、风险和人工核查项
- `risk_review_agent.py` 会复核是否出现买卖建议、目标价、仓位建议、过度推断、证据不足或免责声明缺失

手动分析最新中高优先级事件：

```bat
python analysis_agent.py --output reports\analysis_agent_latest.json
```

重新分析指定事件：

```bat
python analysis_agent.py --event-id 123 --output reports\analysis_agent_123.json
```

单独复核某个分析 JSON：

```bat
type reports\analysis_agent_latest.json | python risk_review_agent.py
```

`analysis_agent.py` 的输入边界是只读的：本地 SQLite、`latest_news_alerts.json`、`universe.csv`、`theme_map.json`。它不读取 `.env`，不接入券商，不访问交易 API，不读取密码、验证码或交易 PIN，也不会自动下单。Telegram 推送由外层 `agent_flow.py` / `notifications.py` 完成。

分析结果必须通过 `agent_schemas.py` 校验：

- 输出必须是结构化 JSON。
- 必须包含 `仅信息提醒，不是买卖建议，不自动交易。`
- 证据不足时 `confidence=low`。
- 没有官方公告或多来源验证时，不能标记 `confidence=high`。
- 不允许输出交易指令、目标价格或持仓比例。

Agent 只做研究辅助，不做交易执行；不会生成订单、不会连接券商、不会读取交易账户。

### 可选 LLM 增强

默认情况下，`analysis_agent.py` 是本地规则型 Agent，不调用外部模型。需要更强的文本分析时，可以打开 OpenAI-compatible LLM 增强层。它只接收本地已过滤事件摘要、证据来源、候选股票池匹配结果，不会接入券商，不会读取交易账户，也不会执行交易。

在 `.env` 中配置：

```env
LLM_ANALYSIS_ENABLED=true
LLM_API_BASE=https://api.openai.com/v1
LLM_API_KEY=你的 LLM API key
LLM_MODEL=gpt-4o-mini
LLM_TIMEOUT_SECONDS=60
LLM_TEMPERATURE=0.1
LLM_JSON_MODE=true
```

如果使用 DeepSeek 等 OpenAI-compatible 服务，只需要替换：

```env
LLM_API_BASE=https://api.deepseek.com/v1
LLM_API_KEY=你的 DeepSeek API key
LLM_MODEL=deepseek-chat
```

手动测试 LLM 增强：

```bat
python analysis_agent.py --llm --output reports\analysis_agent_llm_test.json
```

临时禁用 LLM：

```bat
python analysis_agent.py --no-llm --output reports\analysis_agent_rule_only.json
```

LLM 返回内容会被合并回本地规则结果，只允许改写摘要、关联原因、风险、人工核查项和置信度；股票代码不能新增，最终仍会经过 `agent_schemas.py` 和 `risk_review_agent.py` 检查。若 LLM 调用失败，Agent 会保留本地规则结果，并在 `llm_analysis.status=failed` 中记录简短错误。

运行测试：

```bat
python -m unittest discover -s tests
```

## Telegram 双向控制

`telegram_controller.py` 使用 Telegram Bot API 的 `getUpdates` 轮询方式接收命令，不使用 webhook。它只处理 `TELEGRAM_ALLOWED_CHAT_IDS` 中的 chat_id；未授权 chat_id 会被忽略并写入 `logs/telegram_commands.log`。

安全边界：

- 不支持交易相关命令。
- 不支持任意 shell、Python、PowerShell、Codex 命令。
- 不允许通过 Telegram 修改 `.env`、API key、token、password、webhook secret。
- 修改类命令只会写入 `pending_changes.json`，收到 `/confirm <change_id>` 后才真正写入文件。
- 修改 `config.json`、`universe.csv`、`theme_map.json` 前会自动备份到 `backups/`；当前命令只会修改 `config.json` 和 `universe.csv`。
- 每条 Telegram 回复都会包含 `仅信息提醒，不是买卖建议，不自动交易。`
- 支持受限自然语言控制。比如“根据最新新闻分析当前形势”会映射到分析最新已采集事件，“扫描最新新闻和公告”会映射到固定扫描流程。自然语言只会映射到白名单动作，不会执行任意命令。
- Telegram 面向用户的回复使用中文；分析结果的 Telegram 展示版为中文结构化 JSON。

在 `.env` 中配置：

```env
NOTIFY_CHANNELS=telegram
TELEGRAM_BOT_TOKEN=你的 bot token
TELEGRAM_CHAT_ID=你的默认通知 chat_id
TELEGRAM_ALLOWED_CHAT_IDS=允许控制的 chat_id，可用英文逗号分隔多个
```

手动测试：

```bat
run_telegram_controller.bat
```

然后在 Telegram 中发送：

```text
/start
/help
/status
/keywords
/add_keyword 国产算力
/confirm <change_id>
/scan_now
/analyze_latest
```

也可以发送中文自然语言：

```text
根据最新新闻分析当前形势
扫描最新新闻和公告
查看最近事件
添加关键词 国产算力
删除关键词 国产算力
暂停 2 小时
恢复提醒
```

支持命令：

```text
/start
/help
/status
/latest
/digest today
/scan_now
/analyze_latest
/reanalyze <event_id>
/watch <event_id>
/ignore <event_id>
/keywords
/add_keyword <关键词>
/remove_keyword <关键词>
/queries
/add_query <名称> | <查询语句>
/remove_query <名称>
/watchlist
/add_ticker <股票代码> | <名称> | <市场> | <行业> | <主题逗号分隔> | <关键词逗号分隔>
/remove_ticker <股票代码>
/thresholds
/set_threshold <股票代码> | above或below | <提醒阈值>
/remove_threshold <股票代码> | above或below
/pause <时长，例如 2h>
/resume
/confirm <change_id>
/cancel <change_id>
```

每 1 分钟运行一次 Telegram 控制器：

```bat
schtasks /Create /TN "InvestMonitor Telegram Controller" /TR "\"D:\AI\InvestMonitor\run_telegram_controller.bat\"" /SC MINUTE /MO 1 /F
```

查看、手动运行、删除任务：

```bat
schtasks /Query /TN "InvestMonitor Telegram Controller" /V /FO LIST
schtasks /Run /TN "InvestMonitor Telegram Controller"
schtasks /Delete /TN "InvestMonitor Telegram Controller" /F
```

## 免责声明

本项目是本地信息提醒工具，不是自动交易系统。它不会接入券商，不会读取交易密码、验证码、交易 PIN，不会自动下单，也不会输出交易指令。

仅信息提醒，不是买卖建议，不自动交易。
