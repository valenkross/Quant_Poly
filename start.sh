#!/bin/bash
# 服务器启动脚本：在 tmux session 中运行交易系统
# 由 systemd 调用，start.sh 存活期间 systemd 保持服务状态
# Python 进程退出 → session 消失 → 本脚本退出 → systemd 触发重启

# kill-switch 守卫 (6-15): rolling-WR 安全停机激活时拒绝启动 (告警即停不复活)
if [ -f /home/ubuntu/Quant_Poly/data/kill_switch.json ]; then
    echo "kill_switch 激活, 拒绝启动交易 — 人工排查后删 data/kill_switch.json 才恢复"
    exit 0
fi

# 清理残留 session（重启场景）
tmux kill-session -t trading 2>/dev/null || true

# 兜底强制清场：杀掉任何残留的 src.main python 进程，确保本次为权威重启
# （6-08 事故：手动 quant session 孤儿实例与 cron trading 并行 2 天）
# 仅杀 comm=python 的进程，绝不误伤 tmux server（其 cmdline 也含 src.main 字符串）
for _pid in $(pgrep -f 'src.main' 2>/dev/null); do
    if [ "$(cat /proc/$_pid/comm 2>/dev/null)" = "python" ]; then
        kill "$_pid" 2>/dev/null || true
    fi
done
sleep 2  # 等旧进程退出释放 flock 单例锁

# 创建 tmux session，设定终端尺寸供 Rich TUI 渲染
tmux new-session -d -s trading -x 220 -y 50

# 在 session 中启动交易程序（exec 替换 shell，退出即关闭 pane）
tmux send-keys -t trading \
  'cd /home/ubuntu/Quant_Poly && exec venv/bin/python -m src.main --auto-start' Enter

# 阻塞等待：session 存活则等待，session 消失则退出触发 systemd 重启
while tmux has-session -t trading 2>/dev/null; do
    sleep 5
done
