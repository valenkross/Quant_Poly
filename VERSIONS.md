# 版本记录 — 滞后狙击器 (Lag Sniper)

> 记录每个打标签的版本 + 关键里程碑提交。最后更新: 2026-07-23
> 回退命令: `git checkout <标签名>` → rsync src/ config/ 到服务器 → 重启进程
> 服务器一键回退脚本: `bash /home/ubuntu/rollback.sh` (回 v2.0) 或对应快照目录

---

## 🟢 当前实盘版本: v2.0-lag-sniper (7-23 用户完整回退)

**revert commit** `c034cca` · 2026-07-23 · **完整回退到 v2.0 纯BTC里程碑版(逐字节)**

用户 7-23 决定**完整**回退到 v2.0(不是只回参数): `git checkout cdd64a9 -- src/ config/config.yaml` → src/+config 逐字节=cdd64a9 → 部署重启。进程 924444 起, 余额 $197.75。

| 项 | 值 |
|---|---|
| 标的 | 纯 BTC(ETH 狙击代码**全移除**, 非仅停用) |
| 每单金额 | **$10**(7-23 回退后用户加仓: order_usdc + max_position_usdc 均改 $10) |
| min_move_pct | **0.02%** |
| min_elapsed_s | 180 |
| max_ask | 0.50 |
| eth_5min_record_only | true(仍录制 ETH OB) |
| 结算修复 | ❌ **回退丢失**(v2.0 是 4×30s=120s→Chainlink fallback, razor-thin 判反 bug 回归 — 用户接受"先不管") |
| 对账修复 | ✅ 保留(infra/reconcile_settlements.py 未 revert, 独立审计 cron, 反可事后抓回被误记结算) |

**含义**: 用户要精确回到 7-13 那版验证过的纯 BTC 里程碑代码(89单60.7%+$135.50 5/5天全正), 暂不管结算/对账两个 bug。运行系统(src/+config)逐字节=cdd64a9; 唯一保留的后 v2.0 文件是 infra/reconcile 审计脚本(不在交易主循环, 是重新引入的结算 bug 的事后安全网)。history 保留在 eth-sniper 分支, 想再前进直接 checkout 后续 commit。

---

## 版本标签一览

### v2.0-lag-sniper — 纯 BTC 里程碑版
**commit** `cdd64a9` · 2026-07-13
- **纯 BTC,0 行 ETH 狙击代码**(无 eth_chainlink_feed)
- 每单 **$5** · min_move 0.02% · min_elapsed 180 · max_ask 0.50
- eth_5min_record_only=true(**仍录制 ETH OB**,只是不交易)
- ⚠️ **无结算修复**(razor-thin 判反记账 bug 存在) · ⚠️ 无对账修复
- 实盘验证: 7-12~7-16 共 89 单 54W35L(60.7%)+$135.50,5/5 天全正
- 用途: 最早的纯净回退点;但缺关键修复 + 是 $5

### v2.3-experiments-jul21 — A/B 实验版(保存点)
**commit** `8743bf4` · 2026-07-22
- ETH 停用 · **$10** · **min_move 0.01** · **min_elapsed 150** · max_ask 0.50
- 含结算修复 + 对账修复 + ETH 扩展代码(停用)
- 实验内容: min_move 降到 0.01(回测支撑)、min_elapsed 150 A/B(赌一把,168s 唯一数据点亏损)
- 用途: 保存实验状态,想重启实验随时 checkout

### v2.4-stable-jul22 — 稳定版(已被 7-23 回退取代)
**commit** `53cace2`(+ `b1c5d18` min_move 0.01)· 2026-07-22
- ETH 停用 · **$10** · min_move 0.01 · min_elapsed 180 · max_ask 0.50 · 含结算+对账修复
- 用途: 想回到"带修复的 $10 版",checkout `b1c5d18`

### ⬆ v2.0-lag-sniper — 当前实盘(7-23 完整回退, 见顶部)

---

## 关键里程碑提交时间线

| commit | 日期 | 说明 |
|---|---|---|
| `5346aa9` | — | **滞后狙击 Lag Sniper 诞生** — 本项目首个验证成立的 edge(stale-quote 捕获) |
| `e30e466` | — | min_elapsed 150→180(砍掉 move 未站稳的薄弱段) |
| `336465d` | — | max_ask 0.60→0.55(20 单法医复盘: 贵价成交是全部亏损来源) |
| `cb83514` | — | ETH 5min 仅 OB 录制(数据采集,不交易) |
| **`cdd64a9`** | 7-13 | max_ask 0.55→0.50 · **= v2.0-lag-sniper 标签** |
| `5980d52` | — | ETH 5min 狙击扩展(4 天 OB 扫描验证后开通) |
| **`a13b67d`** | — | **A+B: ETH 部署 + BTC 加仓 $5→$10**(100 单里程碑后) |
| **`d5c233a`** | — | **fix(settlement): Gamma 官方结算等到底 — 修复 razor-thin 判反记账 bug**(关键) |
| `8b91232` | — | max_ask 0.50→0.49(结算纠正后 @0.50 顶格桶暴露 -EV) |
| **`1386187`** | — | **fix(reconcile): 字段映射 bug — 纠正的亏损 pnl 写成 0 而非 -cost**(关键) |
| `a6733a5` | — | 停用 ETH 实盘 eth_enabled true→false(ETH 实盘 0W6L,薄簿 adverse fill) |
| `2758c50` | — | max_ask 0.49→0.50 改回 + 量能信号验证闭环(量能对狙击无用) |
| `6ca4700` | 7-20 | min_move 0.02→0.01%(8 天回测 + FRESH_S 稳健性支撑) |
| `8743bf4` | 7-22 | min_elapsed 180→150 A/B · **= v2.3-experiments 标签** |
| **`53cace2`** | 7-22 | **回退稳定版 · = v2.4-stable 标签** |
| `b1c5d18` | 7-22 | 稳定版基础上 min_move 0.02→0.01(只捡回 min_move 实验) |
| **`c034cca`** | 7-23 | **完整回退运行系统到 v2.0(用户决定, 暂不管结算/对账bug)· 当前实盘** |

---

## 版本对比速查

| | v2.0 | v2.3-实验 | v2.4-稳定(当前) |
|---|---|---|---|
| ETH 狙击代码 | 无 | 有(停用) | 有(停用) |
| ETH OB 录制 | 有 | 有 | 有 |
| 每单金额 | $5 | $10 | $10 |
| min_move | 0.02% | 0.01% | 0.02% |
| min_elapsed | 180 | 150 | 180 |
| max_ask | 0.50 | 0.50 | 0.50 |
| 结算修复 | ❌ | ✅ | ✅ |
| 对账修复 | ❌ | ✅ | ✅ |

**要点**: v2.0 虽"无 ETH 狙击代码",但仍录制 ETH OB(负载相同),且缺结算/对账修复。若想彻底停 ETH 录制,应在当前版设 `eth_5min_record_only=false`(而非回退 v2.0)。
