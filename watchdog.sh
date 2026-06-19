#!/bin/bash
# 进程看门狗 (6-14 加)：交易实例死亡时自动重启，独立于 tmux。
# 防重启风暴：flock -n 独占锁 → 同时只允许一个 watchdog 触发 start.sh；
# start.sh 阻塞为 supervisor 期间持锁，后续 tick 拿不到锁直接跳过。
# 唯一重启路径：本脚本。6h 刷新 cron 改为只 pkill，由本看门狗拉起。
LOCK=/tmp/quant_wd.lock
LOG=/home/ubuntu/Quant_Poly/logs/watchdog.log

exec 9>"$LOCK"
flock -n 9 || exit 0        # 已有 watchdog/supervisor 持锁 → 跳过（防风暴）

# 有任一 comm=python 的 src.main 存活 → 健康，退出（释放锁）
for p in $(pgrep -f 'src.main' 2>/dev/null); do
    if [ "$(cat /proc/$p/comm 2>/dev/null)" = "python" ]; then
        exit 0
    fi
done

# kill-switch 检查 (6-15): rolling-WR 安全停机期间不复活, 留人工排查后删 data/kill_switch.json
if [ -f /home/ubuntu/Quant_Poly/data/kill_switch.json ]; then
    echo "$(date -u +'%F %T') [WATCHDOG] kill_switch 激活, 安全停机中, 拒绝重启(人工清除 data/kill_switch.json 后才恢复)" >> "$LOG"
    exit 0
fi

# 无存活实例 → 重启。start.sh 阻塞为 supervisor，本进程持锁直到实例死亡
echo "$(date -u +'%F %T') [WATCHDOG] 无存活交易实例，拉起 start.sh" >> "$LOG"

# Discord 告警 (6-19): 仅"非计划崩溃自愈"推送; 每日 00:55 计划重启会 touch 标记 → 静默
SCHED=/tmp/quant_scheduled_restart
sched_recent=0
if [ -f "$SCHED" ]; then
    age=$(( $(date +%s) - $(stat -c %Y "$SCHED" 2>/dev/null || echo 0) ))
    [ "$age" -lt 300 ] && sched_recent=1
fi
if [ "$sched_recent" = 0 ]; then
    WH=$(grep '^DISCORD_WEBHOOK_URL=' /home/ubuntu/Quant_Poly/.env 2>/dev/null | cut -d= -f2-)
    if [ -n "$WH" ]; then
        curl -s -m 10 -X POST -H 'Content-Type: application/json' -H 'User-Agent: Mozilla/5.0' \
            -d '{"content":"⚠️ **Quant_Poly 进程看门狗** 交易实例消失(非计划), 已自动重启。请排查崩溃原因(tmux server 死亡 / OOM 等)。"}' \
            "$WH" >> "$LOG" 2>&1
        echo "$(date -u +'%F %T') [WATCHDOG] 已发崩溃自愈 Discord 告警" >> "$LOG"
    fi
fi

cd /home/ubuntu/Quant_Poly && bash start.sh >> /tmp/supervisor.log 2>&1
echo "$(date -u +'%F %T') [WATCHDOG] start.sh 退出（实例已结束），释放锁" >> "$LOG"
