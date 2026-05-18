# infra/ — 独立监控与自动化层

**完全隔离于 src/ 之外**。所有脚本：
- 不 import src 模块
- 通过文件系统 (`logs/`, `data/`, `reports/`) 与主系统通信
- 可单独 cron 触发，单独失败不影响主进程

## 脚本

| 文件 | 频率 | 作用 |
|---|---|---|
| `check_rolling_wr.py` | 30min | 监控最近 100 笔 WR，<65% 触发 kill_switch 并停 tmux |
| `daily_conf_report.py` | 每日 00:30 UTC | 抓 SHADOW + Gamma API → conf 桶 WR 报告 |
| `rolling_retrain.py` | 每日 23:55 UTC | rolling 10d 训 LSTM，atomic 切 symlink |
| `daily_chain_reconcile.py` | 每日 01:15 UTC | Polygon event log vs trades.csv 对账 |

## kill_switch 恢复
触发后 `data/kill_switch.json` 写入原因。**手动**：
1. 查看原因：`cat data/kill_switch.json`
2. 调查是否真问题
3. 删除：`rm data/kill_switch.json`
4. 重启主进程：`bash start.sh`

## Cron 安装
```bash
crontab infra/crontab.example
```

## 输出文件
- `logs/infra.log` — 所有 infra 脚本统一日志
- `data/kill_switch.json` — 触发原因（手动删除恢复）
- `reports/daily_{YYYY-MM-DD}.json` — conf 日报
- `reports/conf_history.csv` — rolling 趋势
- `reports/chain_drift_{YYYY-MM-DD}.csv` — 链上 drift
- `ml/lstm_latest_*` — symlink 到最新模型
- `ml/lstm_v_{YYYY-MM-DD}_*` — 历史版本（保留 30 天）
- `ml/retrain_log.csv` — 每日重训记录
