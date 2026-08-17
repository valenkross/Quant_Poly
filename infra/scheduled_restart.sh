#!/bin/bash
# 每日计划重启（8-17 修A）：kill 前先检查待结算仓位，避免斩断结算写入流程。
# 背景：3620537 事故——00:55 cron kill 时结算正卡在 Gamma 就绪重试中，
#       重启后启动清理丢弃仓位，赢单 SETTLE 记录丢失（链上 redeem 侥幸已完成）。
# 逻辑：
#   positions.json 有持仓 → 每20s复查，最多等10min（5min窗口结算最长~7min完成）
#   等空 → touch 标记 + kill（watchdog 拉起）
#   超时仍有持仓 → 照样 kill（日刷新不能无限拖；丢账由修C启动补记兜底）
LOG=/home/ubuntu/Quant_Poly/logs/watchdog.log
POS=/home/ubuntu/Quant_Poly/logs/positions.json

has_positions() {
    [ -s "$POS" ] && grep -q '"shares"' "$POS" 2>/dev/null
}

if has_positions; then
    echo "$(date -u +'%F %T') [SCHED_RESTART] 有持仓待结算，延迟kill(最多10min)" >> "$LOG"
    for i in $(seq 1 30); do
        sleep 20
        has_positions || break
    done
    if has_positions; then
        echo "$(date -u +'%F %T') [SCHED_RESTART] 等待超时仍有持仓，强制重启(修C兜底补账)" >> "$LOG"
    else
        echo "$(date -u +'%F %T') [SCHED_RESTART] 持仓已清空，执行重启" >> "$LOG"
    fi
fi

touch /tmp/quant_scheduled_restart
for p in $(pgrep -f src.main); do
    [ "$(cat /proc/$p/comm 2>/dev/null)" = "python" ] && kill "$p"
done
