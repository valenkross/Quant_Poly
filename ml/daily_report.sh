#!/bin/bash
# 每日交易诊断报告 — 服务器端运行
# 输出到 logs/daily_report_YYYY-MM-DD.txt
#
# 用法: bash daily_report.sh [YYYY-MM-DD]
#   不传日期 = 当天 UTC

set -u
LOG=/home/ubuntu/Quant_Poly/logs/system.log
TRADES=/home/ubuntu/Quant_Poly/logs/trades.csv
DATE_UTC=${1:-$(date -u +%Y-%m-%d)}
OUT=/home/ubuntu/Quant_Poly/logs/daily_report_${DATE_UTC}.txt

cd /home/ubuntu/Quant_Poly

{
echo "================================================================"
echo "Quant_Poly 每日报告 — UTC ${DATE_UTC}"
echo "生成时间: $(date -u +'%Y-%m-%d %H:%M:%S UTC')"
echo "================================================================"

# 1. 进程健康
echo
echo "[1] 进程状态"
# 仅取 comm=python 的真·交易进程，排除 cmdline 含 src.main 的 tmux server
PID=$(for p in $(pgrep -f 'src.main'); do [ "$(cat /proc/$p/comm 2>/dev/null)" = "python" ] && echo "$p"; done | head -1)
if [ -n "$PID" ]; then
    echo "  PID: $PID"
    echo "  运行时长: $(ps -o etime= -p $PID 2>/dev/null | tr -d ' ')"
    echo "  CPU%: $(ps -o pcpu= -p $PID 2>/dev/null | tr -d ' ')%"
    echo "  Mem%: $(ps -o pmem= -p $PID 2>/dev/null | tr -d ' ')%"
else
    echo "  ❌ PROCESS NOT RUNNING"
fi

# 2. 当日交易
echo
echo "[2] 当日交易 (UTC ${DATE_UTC})"
TODAY_TRADES=$(awk -F, -v d="$DATE_UTC" '$1 ~ "^"d {print}' "$TRADES")
N_BUY=$(echo "$TODAY_TRADES" | grep -c ',BUY,' || true)
N_SELL=$(echo "$TODAY_TRADES" | grep -c ',SELL,' || true)
N_SETTLE=$(echo "$TODAY_TRADES" | grep -c ',SETTLE,' || true)
# trades.csv 用 RFC 4180 \r\n 行尾，awk $NF 包含 \r — 必须 gsub 后再比
N_WIN=$(echo "$TODAY_TRADES" | awk -F, '{gsub(/\r/, "")} $NF=="WIN"' | wc -l)
N_LOSS=$(echo "$TODAY_TRADES" | awk -F, '{gsub(/\r/, "")} $NF=="LOSS"' | wc -l)
PNL=$(echo "$TODAY_TRADES" | awk -F, '{sum+=$9} END{printf "%.2f", sum}')

echo "  BUY 笔数:    $N_BUY"
echo "  SELL 笔数:   $N_SELL"
echo "  SETTLE 笔数: $N_SETTLE"
echo "  WIN:        $N_WIN"
echo "  LOSS:       $N_LOSS"
TOTAL_RESULT=$((N_WIN + N_LOSS))
if [ "$TOTAL_RESULT" -gt 0 ]; then
    WR=$(awk "BEGIN{printf \"%.1f\", $N_WIN*100/$TOTAL_RESULT}")
    echo "  胜率:       ${WR}%"
fi
echo "  净 P&L:     \$${PNL}"

# 3. Gate 触发统计（当日）
echo
echo "[3] Gate 实战统计 (UTC ${DATE_UTC})"
DAY_LOG=$(awk -v d="$DATE_UTC" '$1 == d' "$LOG" 2>/dev/null || true)
echo -n "  信号生成:           "; echo "$DAY_LOG" | grep -c 'min_edge=' 2>/dev/null || echo 0
echo -n "  OB_HEALTH 拦截:     "; echo "$DAY_LOG" | grep -c 'OB_HEALTH_BLOCK' 2>/dev/null || echo 0
echo -n "  D_KL 拦截:          "; echo "$DAY_LOG" | grep -c '\[D_KL\]' 2>/dev/null || echo 0
echo -n "  vol_regime 拦截:    "; echo "$DAY_LOG" | grep -c 'GATE_BLOCK\[volatility_regime\]' 2>/dev/null || echo 0
echo -n "  ENTROPY_COLLAPSE:   "; echo "$DAY_LOG" | grep -c 'ENTROPY_COLLAPSE' 2>/dev/null || echo 0
echo -n "  Sharpe 暂停:        "; echo "$DAY_LOG" | grep -c 'Sharpe 暂停' 2>/dev/null || echo 0
echo -n "  OB_EXPIRY 累计:     "; grep 'OB_EXPIRY' "$LOG" | tail -1 | grep -oE '累计 [0-9]+' || echo "无"
echo -n "  HARD_SL_SPIKE:      "; echo "$DAY_LOG" | grep -c 'HARD_SL_SPIKE' 2>/dev/null || echo 0
echo -n "  HARD_SL_MEDIUM:     "; echo "$DAY_LOG" | grep -c 'HARD_SL_MEDIUM' 2>/dev/null || echo 0

# 4. WS 健康
echo
echo "[4] WS 连接健康 (当日)"
echo -n "  运行时 INVALID 重连: "; echo "$DAY_LOG" | grep -c '运行时非热订阅' 2>/dev/null || echo 0
echo -n "  WS 总断线:          "; echo "$DAY_LOG" | grep -c 'WS 连接已关闭' 2>/dev/null || echo 0
echo -n "  REST 退化:          "; echo "$DAY_LOG" | grep -c 'OB_UP=REST OB_DN=REST' 2>/dev/null || echo 0

# 5. 异常 / 错误
echo
echo "[5] 异常 / 错误（当日 last 10）"
echo "$DAY_LOG" | grep -E '\[ERROR\]|Traceback|Exception' | tail -10 | sed 's/^/  /' || echo "  无"

# 6. P0 改动验证
echo
echo "[6] P0 改动持续验证"
P0_OB_RATE=$(echo "$DAY_LOG" | grep -c 'OB_HEALTH_BLOCK' 2>/dev/null || echo 0)
P0_VOL_RATE=$(echo "$DAY_LOG" | grep -c 'GATE_BLOCK\[volatility_regime\]' 2>/dev/null || echo 0)
echo "  OB_HEALTH 当日总数: $P0_OB_RATE (P0前 ~3,250/h, 目标 < 1,000/h)"
echo "  vol_regime 当日总数: $P0_VOL_RATE (P0 后期望 = 0)"

# 7. 余额
echo
echo "[7] 余额（最近）"
tail -300 "$LOG" | grep -oE 'USDC 余额: \$[0-9.]+' | tail -1 | sed 's/^/  /' || echo "  无"

# 8. 最后 5 笔交易详情
echo
echo "[8] 最后 5 笔交易"
echo "$TODAY_TRADES" | tail -5 | sed 's/^/  /'

echo
echo "================================================================"
echo "报告结束"
echo "================================================================"

} > "$OUT" 2>&1

echo "报告已写入: $OUT"
echo
cat "$OUT"
