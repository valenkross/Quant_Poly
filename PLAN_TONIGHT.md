# 今晚执行计划（2026-05-18 22:00+ 北京时间）

> 用户出门，本地关机，回来后执行。说"执行 PLAN_TONIGHT" 即可恢复上下文。

## 背景
- 基建 #1-#4 已部署 cron 但 #1 (rolling_retrain) 因服务器缺 May 7-14 sqlite 而 SKIP_MISSING_DATA
- 服务器磁盘 25G 自由，但需自动 gzip + 清理才能长期持续
- 选定方案 A：server-side 训练 + auto-gzip（不走本地下载方案）

## 5 步执行（依次）

### Step 1: 清理服务器重复 raw sqlite（释放 5.4G）
```bash
ssh ireland "rm /home/ubuntu/Quant_Poly/logs/ob_history_2026-05-15.sqlite \
                /home/ubuntu/Quant_Poly/logs/ob_history_2026-05-16.sqlite && \
             df -h /"
```
保留 .gz 版本即可，retrain 会按需解压。

### Step 2: 改造 infra/rolling_retrain.py 支持 .sqlite.gz
- `extract_with_timestamps(db_path)` 检测 `.sqlite.gz` → 解压到 `/home/ubuntu/tmp_train/{name}.sqlite` → 读 → 用完删
- 不用 `/tmp`（只有 953MB），用 `/home/ubuntu/tmp_train/`（在 30G root 上）
- 加 `mkdir -p` + `rm` 清理逻辑

### Step 3: 加 gzip auto-rotation cron
```cron
# 每日 UTC 00:05：gzip 昨日完整 sqlite + 删 raw（保留 .gz）
5 0 * * * cd /home/ubuntu/Quant_Poly/logs && \
  YEST=$(date -u -d "yesterday" +%Y-%m-%d) && \
  [ -f ob_history_${YEST}.sqlite ] && [ ! -f ob_history_${YEST}.sqlite.gz ] && \
  gzip ob_history_${YEST}.sqlite || true
```
位置：crontab -e 加在 #4 chain_reconcile 之前。

### Step 4: 立即手动测试改造后的 retrain
- 用现有 May 15.gz + May 16.gz + May 17.sqlite 测试解压流程
- 验证 `/home/ubuntu/tmp_train/` 创建 + 解压 + 清理
- 即使 SKIP_MISSING_DATA 也要确认逻辑链路无 bug

### Step 5（可选）: backfill May 8-14 sqlite.gz 到服务器
- 本地有 May 8-14.gz（共 7×250MB ≈ 1.75GB）
- 用 scp 串行上传（之前实测下行 100-175KB/s，上行应类似）
- 预计 ~3-4h（可后台跑）
- 完成后明天 00:15 cron 第一次真正训出新 lstm_v_2026-05-19_*

## 不需要做的（确认状态正常）
- ✅ 主交易仍 dry_run（无新订单）
- ✅ V7 shadow_mode 仍在跑（积累 SHADOW 数据）
- ✅ 4 个 cron 仍激活（在用户离线期间会正常 fire）：
  - `*/30 * * * *` check_rolling_wr — 因 baseline 设了 now，trades.csv 无新数据，会输出 "no trades available"
  - `30 0 * * *` daily_conf_report — 明天会跑 May 18 (主要 V7) 报告
  - `15 0 * * *` rolling_retrain — 明天 SKIP_MISSING_DATA（除非 Step 5 完成）
  - `15 1 * * *` daily_chain_reconcile — 正常生成 chain_drift_history.csv 一行

## 用户回来时的恢复指令
**对 Claude 说**："执行 PLAN_TONIGHT 的 5 步"
或更细粒度：
- "做 Step 1"（清理）
- "做 Step 2"（改 retrain）
- "做 Step 5"（backfill 上传）

## 关联文件
- `infra/rolling_retrain.py` — Step 2 改这个
- `infra/crontab.example` — Step 3 加新行
- 服务器 `crontab -l` — Step 3 实际 install
- 本地 `data/ob_archive/ob_history_2026-05-{08-14}.sqlite.gz` — Step 5 上传源

## 风险与回退
- Step 1 删除前已确认 .gz 完整（189M+252M 都在）；如果误删，本地有备份可重传
- Step 2 改的是 retrain 而非主进程，失败不影响 trading
- Step 3 cron 失败仅影响磁盘自动管理，可手动 gzip
- Step 5 上传中断可断点续传（用 split chunks 同之前 SCP 经验）

---
**生成时间**: 2026-05-18 03:40 UTC (11:40 北京)
**预期执行**: 2026-05-18 14:00 UTC (22:00 北京) 之后
