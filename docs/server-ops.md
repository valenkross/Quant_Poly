# 爱尔兰服务器运维手册

## 基本信息

| 项目 | 值 |
|------|---|
| 服务器 IP | 108.129.118.156 |
| 区域 | AWS eu-west-1（爱尔兰） |
| 系统 | Ubuntu 26.04 LTS |
| SSH 密钥 | `D:/cc_workspace/Quant_Poly/Kross_Ireland.pem` |
| 项目路径 | `/home/ubuntu/Quant_Poly` |
| 服务名 | `quant-poly` |

---

## SSH 连接

```bash
ssh -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" -o StrictHostKeyChecking=no ubuntu@108.129.118.156
```

在 Claude Code 中用 `!` 前缀远程执行：

```
! ssh -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" -o StrictHostKeyChecking=no ubuntu@108.129.118.156 "命令"
```

---

## 服务管理

```bash
# 查看服务状态
sudo systemctl status quant-poly

# 启动服务
sudo systemctl start quant-poly

# 停止服务
sudo systemctl stop quant-poly

# 重启服务
sudo systemctl restart quant-poly

# 开机自启（已启用）
sudo systemctl enable quant-poly

# 禁用开机自启
sudo systemctl disable quant-poly
```

---

## 查看 TUI 界面

系统运行在服务器的 tmux session `trading` 中，本地 SSH 进去 attach 即可看到完整 TUI：

```bash
ssh -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" -t ubuntu@108.129.118.156 "tmux attach -t trading"
```

- **退出 TUI 但保持系统运行**：`Ctrl+B`，再按 `D`（detach）
- **列出所有 session**：`tmux ls`
- **强制停止系统**（在 TUI 内）：按 `Q` → `Y` 紧急停止，或直接 `sudo systemctl stop quant-poly`

> 注意：在 tmux 内按 `Ctrl+C` 会杀死 Python 进程，systemd 会在 30 秒后自动重启。

---

## 日志查看

```bash
# 实时跟踪日志（最常用）
tail -f ~/Quant_Poly/logs/system.log

# 查看最近 50 行
tail -50 ~/Quant_Poly/logs/system.log

# 查看 systemd 系统日志（启动失败时用）
sudo journalctl -u quant-poly -f

# 查看交易记录
tail -30 ~/Quant_Poly/logs/trades.csv

# 查看当前持仓
cat ~/Quant_Poly/logs/positions.json
```

---

## 代码更新部署

本地修改代码后，依次执行：

```bash
# 1. 本地 git commit + push（已自动完成）

# 2. 上传修改的文件到服务器（按需替换路径）
scp -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" \
  "D:/cc_workspace/Quant_Poly/src/main.py" \
  ubuntu@108.129.118.156:~/Quant_Poly/src/

# 3. 重启服务生效
ssh -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" ubuntu@108.129.118.156 \
  "sudo systemctl restart quant-poly"
```

**上传整个 src 目录：**
```bash
scp -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" -r \
  "D:/cc_workspace/Quant_Poly/src" \
  ubuntu@108.129.118.156:~/Quant_Poly/
```

**上传 config：**
```bash
scp -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" -r \
  "D:/cc_workspace/Quant_Poly/config" \
  ubuntu@108.129.118.156:~/Quant_Poly/
```

---

## 紧急操作

### 清空幽灵持仓（positions.json）
```bash
ssh -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" ubuntu@108.129.118.156 \
  "echo '{}' > ~/Quant_Poly/logs/positions.json && sudo systemctl restart quant-poly"
```

### 紧急停止交易
```bash
ssh -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" ubuntu@108.129.118.156 \
  "sudo systemctl stop quant-poly"
```

### 查看进程资源占用
```bash
ssh -i "D:/cc_workspace/Quant_Poly/Kross_Ireland.pem" ubuntu@108.129.118.156 \
  "ps aux | grep python && free -h && df -h /"
```

---

## 日常监控要点

查看日志时重点关注以下关键词：

| 关键词 | 含义 |
|--------|------|
| `>>> GTC 入场` / `>>> FAK 入场` | 有新入场信号并下单 |
| `退出执行` | 仓位已平仓 |
| `[扫尾]` | 止损残余自动清零（正常） |
| `风控拦截: 已达市场数量上限` | 若持续出现且TUI无仓位，检查幽灵持仓 |
| `ERROR` | 需要关注的错误 |
| `GTC 撤单: 原因=direction_flip` | 方向翻转撤单，正常行为 |
| `结算兜底(强制LOSS)` | 结算链兜底触发，检查原因 |
| `累计 P&L` | 每次退出时打印的总盈亏 |

---

## 服务器配置说明

- **代理**：服务器在爱尔兰，`config.yaml` 中 `proxy: ""` 不使用代理
- **启动参数**：`--auto-start` 跳过观察模式直接进入实盘
- **Python 环境**：`/home/ubuntu/Quant_Poly/venv/`
- **无 Swap**：1.9GB RAM，正常运行约占 100-150MB，充裕

---

## systemd 服务文件位置

```
/etc/systemd/system/quant-poly.service
```

完整内容：
```ini
[Unit]
Description=Quant Poly BTC Trading Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/Quant_Poly
ExecStart=/home/ubuntu/Quant_Poly/venv/bin/python -m src.main --auto-start
Restart=always
RestartSec=30
StandardOutput=null
StandardError=journal
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

`Restart=always` + `RestartSec=30`：任何原因崩溃后 30 秒自动重启。
