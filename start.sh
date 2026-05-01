#!/bin/bash
# 服务器启动脚本：在 tmux session 中运行交易系统
# 由 systemd 调用，start.sh 存活期间 systemd 保持服务状态
# Python 进程退出 → session 消失 → 本脚本退出 → systemd 触发重启

# 清理残留 session（重启场景）
tmux kill-session -t trading 2>/dev/null || true

# 创建 tmux session，设定终端尺寸供 Rich TUI 渲染
tmux new-session -d -s trading -x 220 -y 50

# 在 session 中启动交易程序（exec 替换 shell，退出即关闭 pane）
tmux send-keys -t trading \
  'cd /home/ubuntu/Quant_Poly && exec venv/bin/python -m src.main --auto-start' Enter

# 阻塞等待：session 存活则等待，session 消失则退出触发 systemd 重启
while tmux has-session -t trading 2>/dev/null; do
    sleep 5
done
