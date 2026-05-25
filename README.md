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

新增的 `analysis_agent.py` 会在新闻、公告和宏观事件已经采集并经过规则过滤后，再从本地 SQLite 读取事件，生成结构化 JSON：

- 可关注行业清单
- 国内可关注股票清单，股票只能来自 `universe.csv`
- 当前关注股票中的风险股票与风险等级
- 每个股票的匹配原因、证据链接、风险和人工核查项

运行分析但不发送通知：

```bat
python analysis_agent.py --hours 24 --output reports\analysis_agent_latest.json
```

运行分析并发送通知：

```bat
python analysis_agent.py --hours 24 --send --output reports\analysis_agent_latest.json
```

单独查看风险复核 JSON：

```bat
python risk_review_agent.py --hours 24
```

`analysis_agent.py` 的输入边界是只读的：本地 SQLite、`universe.csv`、`theme_map.json`、`source_rank.json`。它不读取 `.env`，不接入券商，不访问交易 API，不读取密码、验证码或交易 PIN，也不会自动下单。

分析结果必须通过 `schemas.py` 校验：

- 输出必须是结构化 JSON。
- 必须包含 `仅信息提醒，不是买卖建议，不自动交易。`
- 证据不足时 `confidence=low`。
- 没有官方公告或多来源验证时，不能标记 `priority=high`。
- 不允许输出交易指令、目标价格或持仓比例。

通知发送由 `notify.py` 做二次过滤，只会推送 `priority` 为 `high` 或 `medium` 的结果，`low` 结果仅保留在本地 JSON 中。

运行测试：

```bat
python -m unittest discover -s tests
```

## 免责声明

本项目是本地信息提醒工具，不是自动交易系统。它不会接入券商，不会读取交易密码、验证码、交易 PIN，不会自动下单，也不会输出交易指令。

仅信息提醒，不是买卖建议，不自动交易。
