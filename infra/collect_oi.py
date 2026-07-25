#!/usr/bin/env python3
"""OI采集器(7-26): 拉 BTC 永续未平仓合约 → 持久CSV, 供 OI动量特征回测(见学习笔记§10)。
主 OKX oiUsd(美元计价, live bot 主交易所) + 辅 Binance openInterest(BTC张, 最大永续场)。
独立脚本, 不碰交易逻辑。cron 每分钟跑。带超时防挂。输出 logs/oi_history.csv: ts,oi_usd_okx,oi_btc_binance
"""
import urllib.request, json, time, sys

OUT = '/home/ubuntu/Quant_Poly/logs/oi_history.csv'

def fetch(url, t=8):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=t) as r:
            return json.load(r)
    except Exception:
        return None

now = int(time.time())
okx = fetch("https://www.okx.com/api/v5/public/open-interest?instId=BTC-USDT-SWAP")
bnb = fetch("https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT")

oi_usd = ''
if okx and okx.get('data'):
    try: oi_usd = f"{float(okx['data'][0]['oiUsd']):.0f}"
    except Exception: pass
oi_btc = ''
if bnb:
    try: oi_btc = f"{float(bnb['openInterest']):.3f}"
    except Exception: pass

if oi_usd or oi_btc:
    with open(OUT, 'a') as f:
        f.write(f"{now},{oi_usd},{oi_btc}\n")
else:
    sys.stderr.write(f"[collect_oi] {now} 两家均失败\n")
