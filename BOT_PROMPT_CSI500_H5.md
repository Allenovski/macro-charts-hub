# Dot 机器人每日定时任务配置指引（510500 中证500ETF · H5_tri 策略）

> 本模块已直接集成进 `Allenovski/macro-charts-hub` 仓库（零新增依赖，复用现有 `.venv`），原有周日宏观看板（`python run_all.py`）不受任何影响。

---

## 一、推荐定时时间（北京时间）

- **最佳时间：每个交易日早上 08:50（开盘前 40 分钟）**
  - 原因：中证金融的上一交易日全市场融资余额通常在**次日早上 08:30–08:45** 发布；08:50 运行可直接拿到 100% 完整的昨日三因子信号，赶在 **09:30 开盘** 精确执行 `T+1` 变档指令。
- **可选补充**：也可在每个交易日 20:30 预跑一次看收盘走势（此时若当日融资余额未出，脚本会自动标注 `margin_pending: true` 并沿用最近完整信号日，提醒次日 08:50 复核）。

---

## 二、直接复制发给 Dot 的任务指令（Prompt）

```text
请帮我在云端电脑里新增一个每日交易日定时任务（每周一至周五北京时间 08:50 运行）：

1. 进入 macro-charts-hub 仓库目录，先执行：
   git pull --ff-only
   .venv/bin/python run_all.py --only csi500_h5

2. 运行完成后，读取 outputs/latest/csi500_h5_summary.json，并发送 outputs/latest/06_csi500_h5_signal.png 图片给我。

3. 文案发送规则（严格按 JSON 中的 detail 字段判断）：
   - 当 detail.action_required == true（触发买点/卖点变档）时：
     【强提醒】置顶标红/加粗提醒我「🚨 510500 触发变档操作」，明确告诉我今日 09:30 开盘要把权益仓位从 prev_target_weight 调到 target_weight，并附上 detail.bot_message_zh 里的三开关变化原因、T+2 保守核对档位、以及月度定投新钱的处理建议。
   - 当 detail.action_required == false（未变档）时：
     发送图片 + 简明日常播报（可直接转发 detail.bot_message_zh），告诉我继续维持当前档位不动即可。
   - 如果 success == false 或 degraded == true，请明确提示我哪个数据源拉取异常，不要猜测信号。
```

---

## 三、关键 JSON 字段速查（`outputs/latest/csi500_h5_summary.json`）

| 字段 | 含义 |
|---|---|
| `images` | 图片路径列表：`["outputs/latest/06_csi500_h5_signal.png"]` |
| `detail.action_required` | **是否需要买卖调仓**（`true` = 今日开盘要调仓，`false` = 维持原档不动） |
| `detail.action_type` | `"BUY_UP"`（变档加仓）/ `"SELL_DOWN"`（变档减仓）/ `"HOLD"`（维持不动） |
| `detail.prev_target_weight` → `detail.target_weight` | 上一档位 → 最新目标权益仓位（`0% / 33.3% / 66.7% / 100%`） |
| `detail.t2_target_weight` | 保守 T+2 延迟核对目标仓位 |
| `detail.margin_pending` | 若为 `true`，说明最新交易日收盘价已出但当日融资余额尚未发布，信号暂基于上一完整交易日 |
| `detail.bot_message_zh` | 已经排版好的完整中文播报 + 买卖执行 + 月度定投指引，Dot 可直接转发 |
