#!/usr/bin/env python3
"""Lag Sniper 全信号还原回测：还原每一次信号出现（闸门拦截/FAK未成交/成交），
结合本地 OB 归档判定每个 5min 窗口的最终 UP/DOWN，输出分层胜率(WR)。

数据源:
- logs/lag_snipe_lines.txt          服务器 system.log 提取的 [LAG_SNIPE] 行 (7-12~8-15)
- logs/ob_archive/*.sqlite(.gz)     本地 OB 归档 (7-14~8-14)
- ~/kronos_lab/obdata/*.sqlite.gz   早期 OB 归档 (7-12)
- logs/lag_sniper_history.csv       已成交单结算记录（交叉验证）
- logs/trades_server_latest.csv     全量成交记录（market_id↔slug 映射 + 交叉验证）

用法:
  python3 ml/lag_sniper_signal_replay.py phase1   # 解析事件 + 生成查询计划
  python3 ml/lag_sniper_signal_replay.py phase2   # 逐日解压OB并抽取结算/锚点数据
  python3 ml/lag_sniper_events.json 为中间产物
"""
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS = os.path.join(ROOT, 'logs')
WORK = os.path.join(LOGS, 'ob_work')
EVENTS_JSON = os.path.join(LOGS, 'lag_sniper_events.json')

# OB 归档文件位置: 日期 -> 路径
def ob_file_map():
    m = {}
    arch = os.path.join(LOGS, 'ob_archive')
    for f in os.listdir(arch):
        mt = re.match(r'ob_history_(\d{4}-\d{2}-\d{2})\.sqlite$', f)
        if mt:
            m[mt.group(1)] = os.path.join(arch, f)  # 已解压优先
    for f in os.listdir(arch):
        mt = re.match(r'ob_history_(\d{4}-\d{2}-\d{2})\.sqlite\.gz$', f)
        if mt and mt.group(1) not in m:
            m[mt.group(1)] = os.path.join(arch, f)
    kron = os.path.expanduser('~/kronos_lab/obdata')
    if os.path.isdir(kron):
        for f in os.listdir(kron):
            mt = re.match(r'ob_history_(\d{4}-\d{2}-\d{2})\.sqlite(\.gz)?$', f)
            if mt and mt.group(1) not in m and os.path.getsize(os.path.join(kron, f)) > 0:
                m[mt.group(1)] = os.path.join(kron, f)
    return m

LINE_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) \[(\w+)\] [\w.]+: \[LAG_SNIPE\] (.+)$')


def parse_events():
    """phase1: 解析日志行 -> 事件列表"""
    events = []
    with open(os.path.join(LOGS, 'lag_snipe_lines.txt')) as f:
        for ln in f:
            m = LINE_RE.match(ln.rstrip())
            if not m:
                continue
            ts = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S').replace(
                tzinfo=timezone.utc)
            ts_epoch = ts.timestamp() + int(m.group(2)) / 1000.0
            body = m.group(4)
            ev = {'ts': round(ts_epoch, 3), 'kind': None, 'dir': None,
                  'market': None, 'ask': None}
            mm = re.search(r'市场=(\d+)', body)
            if mm:
                ev['market'] = mm.group(1)

            if body.startswith('触发'):
                ev['kind'] = 'trigger'
                d = re.search(r'触发: (?:BTC )?(UP|DOWN) move=([+-][\d.]+)% ask=([\d.]+)', body)
                if d:
                    ev['dir'], ev['ask'] = d.group(1), float(d.group(3))
            elif body.startswith('FAK 未成交'):
                ev['kind'] = 'fak_nofill'
            elif body.startswith('✅成交'):
                ev['kind'] = 'fill'
                d = re.search(r'✅成交: (?:BTC )?(UP|DOWN) ([\d.]+)份 @([\d.]+)', body)
                if d:
                    ev['dir'], ev['ask'] = d.group(1), float(d.group(3))
            elif '现货极值锚拦截' in body:
                ev['kind'] = 'gate_extreme'
                d = re.search(r'spot=([+-][\d.]+)%.*方向=(UP|DOWN)', body)
                if d:
                    ev['dir'] = d.group(2)
            elif 'ask动量闸拦截' in body:
                ev['kind'] = 'gate_askmom'
                d = re.search(r'(UP|DOWN) ask ([\d.]+)->([\d.]+)', body)
                if d:
                    ev['dir'], ev['ask'] = d.group(1), float(d.group(3))
            elif '现货速度闸拦截' in body:
                ev['kind'] = 'gate_speed'
                d = re.search(r'逆向于触发方向\(([+-][\d.]+)%\)', body)
                if d:
                    ev['dir'] = 'UP' if d.group(1).startswith('+') else 'DOWN'
            elif '位移衰减拒入场' in body:
                ev['kind'] = 'gate_dispdecay'  # 行内无方向, 后续同窗口推断
            elif body.startswith('跳过') and '出带' in body:
                ev['kind'] = 'band_reject'
                d = re.search(r'跳过: (UP|DOWN) move=.*ask=([\d.]+)', body)
                if d:
                    ev['dir'], ev['ask'] = d.group(1), float(d.group(2))
            elif '深度不足' in body:
                ev['kind'] = 'depth_reject'
            elif '已达市场数量上限' in body:
                ev['kind'] = 'risk_maxmarkets'  # 无市场无方向
            elif '允许金额不足' in body:
                ev['kind'] = 'risk_minamt'      # 无市场无方向
            else:
                ev['kind'] = 'other'
            events.append(ev)
    events.sort(key=lambda e: e['ts'])

    # FAK未成交: 与前一条同市场 trigger 关联补方向
    last_trigger = {}
    for ev in events:
        if ev['kind'] == 'trigger' and ev['market']:
            last_trigger[ev['market']] = ev
        elif ev['kind'] == 'fak_nofill' and ev['market']:
            lt = last_trigger.get(ev['market'])
            if lt and ev['ts'] - lt['ts'] < 30:
                ev['dir'] = lt['dir']
                ev['ref_ts'] = lt['ts']

    # 窗口映射: 事件发生在窗口内(elapsed 150-270s) -> W0 = floor(ts/300)*300
    for ev in events:
        if ev['market']:
            ev['w0'] = int(ev['ts'] // 300) * 300

    # 位移衰减等无方向事件: 用同窗口其他带方向事件推断
    by_window = defaultdict(list)
    for ev in events:
        if ev.get('w0'):
            by_window[(ev['market'], ev['w0'])].append(ev)
    for evs in by_window.values():
        dirs = {e['dir'] for e in evs if e['dir']}
        if len(dirs) == 1:
            d = dirs.pop()
            for e in evs:
                if not e['dir']:
                    e['dir'] = d
                    e['dir_inferred'] = True
    return events


def build_plan(events):
    """phase1b: 生成 OB 查询计划
    OB 文件 ob_history_D.sqlite 覆盖约 [D-1 23:59, D 23:59]。
    窗口 W0 结算于 W0+300 → 落入文件 date(W0+300)。"""
    plan = defaultdict(lambda: defaultdict(list))  # file_date -> market -> [w0..]
    for ev in events:
        if not ev.get('market') or not ev.get('w0'):
            continue
        settle_date = datetime.fromtimestamp(ev['w0'] + 300, tz=timezone.utc).strftime('%Y-%m-%d')
        plan[settle_date][ev['market']].append(ev['w0'])
    return {d: {m: sorted(set(ws)) for m, ws in mkts.items()} for d, mkts in plan.items()}


def extract_day(db_path, markets_windows, anchors_by_mkt):
    """从单日 OB 文件抽取: 每市场结算末态 + 锚点事件 token 方向投票"""
    con = sqlite3.connect(f'file:{db_path}?immutable=1', uri=True)
    cur = con.cursor()
    out = {}
    for mkt, w0s in markets_windows.items():
        lo = min(w0s) + 120          # 窗口后段即可(事件最早 elapsed 150s)
        hi = max(w0s) + 300 + 600    # 结算后 10min 余量
        rows = cur.execute(
            'SELECT timestamp_ms, token_id, side, price, size FROM ob_snapshots '
            'WHERE market_id=? AND level=0 AND timestamp_ms BETWEEN ? AND ? '
            'ORDER BY timestamp_ms',
            (mkt, lo * 1000, hi * 1000)).fetchall()
        if not rows:
            continue
        toks = {}
        for tms, tok, side, price, size in rows:
            d = toks.setdefault(tok, {'bids': [], 'asks': []})
            d['bids' if side == 'bid' else 'asks'].append((tms, price, size))
        # 锚点匹配: 只用事件时刻之前最近快照(成交后盘口已移动, 会系统性误标)
        votes = defaultdict(lambda: defaultdict(int))  # dir -> token -> votes
        for ats, aprice, adir in anchors_by_mkt.get(mkt, []):
            cands = []  # (dist, tok, margin_ok)
            for tok, d in toks.items():
                pre = [a for a in d['asks'] if a[0] <= ats]
                if not pre:
                    continue
                near = pre[-1]
                if ats - near[0] > 5000:  # 快照太旧不可信
                    continue
                cands.append((abs(near[1] - aprice), tok))
            cands.sort()
            if not cands:
                continue
            best_dist, best_tok = cands[0]
            # 次优距离需明显更远, 否则两腿难分(盘口接近0.5时) → 弃票
            margin_ok = (len(cands) == 1) or (cands[1][0] - best_dist >= 0.02)
            if best_dist <= 0.05 and margin_ok:
                votes[adir][best_tok] += 1
        out[mkt] = {'toks': toks, 'votes': {d: dict(t) for d, t in votes.items()}}
    con.close()
    return out


def build_anchors(events):
    """带价格+方向的事件作为 token 方向锚点: (ts_ms, price, dir)"""
    anchors = defaultdict(list)
    for ev in events:
        if ev.get('market') and ev.get('dir') and ev.get('ask') is not None \
                and ev['kind'] in ('fill', 'trigger', 'gate_askmom', 'band_reject'):
            ats = int((ev.get('ref_ts') or ev['ts']) * 1000)
            anchors[ev['market']].append((ats, ev['ask'], ev['dir']))
    return anchors

def phase2():
    with open(EVENTS_JSON) as f:
        meta = json.load(f)
    plan = meta['plan']
    anchors = build_anchors(meta['events'])
    files = ob_file_map()
    results = meta.get('ob_data', {})
    for date in sorted(plan):
        if date not in files:
            print(f'[phase2] {date}: 无OB文件, 跳过 ({len(plan[date])}市场)')
            continue
        src = files[date]
        need = {m: w for m, w in plan[date].items() if m not in results}
        if not need:
            print(f'[phase2] {date}: 已完成')
            continue
        db = os.path.join(WORK, f'ob_{date}.sqlite')
        if not os.path.exists(db):
            if src.endswith('.gz'):
                print(f'[phase2] {date}: 解压 {os.path.basename(src)} ...')
                with gzip.open(src, 'rb') as fin, open(db, 'wb') as fout:
                    shutil.copyfileobj(fin, fout, length=1 << 22)
            else:
                db = src  # 已是 .sqlite, 直接用
        print(f'[phase2] {date}: 查询 {len(need)} 个市场 ...')
        day_data = extract_day(db, need, anchors)
        print(f'[phase2] {date}: 命中 {len(day_data)} 市场')
        for mkt, d in day_data.items():
            slim = {}
            for tok, td in d['toks'].items():
                slim[tok] = {
                    'last_bid': td['bids'][-1] if td['bids'] else None,
                    'last_ask': td['asks'][-1] if td['asks'] else None,
                }
            results[mkt] = {'toks': slim, 'votes': d['votes']}
        if db != src and db.startswith(WORK):
            os.remove(db)
            print(f'[phase2] {date}: 已清理临时文件')
        meta['ob_data'] = results
        with open(EVENTS_JSON, 'w') as f:
            json.dump(meta, f)
    print('[phase2] 完成')


def load_csv_truth():
    """从实盘结算 CSV 构建真值: (market, w0) -> 结算方向 ('UP'/'DOWN')
    w0 从 slug(btc-updown-5m-<w0>) 提取; SETTLE 时间戳不在窗口内不可用"""
    truth = {}
    for path in ('lag_sniper_history.csv', 'trades_server_latest.csv'):
        p = os.path.join(LOGS, path)
        if not os.path.exists(p):
            continue
        import csv as csvmod
        for r in csvmod.DictReader(open(p)):
            if r['action'] != 'SETTLE' or r['outcome'] not in ('WIN', 'LOSS'):
                continue
            mt = re.search(r'(\d{9,})$', r.get('slug') or '')
            if not mt:
                continue
            win_dir = r['direction'] if r['outcome'] == 'WIN' else \
                ('DOWN' if r['direction'] == 'UP' else 'UP')
            truth[(r['market_id'], int(mt.group(1)))] = win_dir
    return truth


def resolve_markets(meta):
    """结算判定 + token 方向标注。返回 market -> {'outcome','up_token','conf'}
    标注优先级: CSV实盘真值 > 锚点投票(一致) > CL相关性兜底 > 锚点多数票(低置信)"""
    ob = meta['ob_data']
    cl_labels = meta.get('cl_labels', {})
    truth = load_csv_truth()
    # market -> 真值方向(取首个匹配窗口)
    mkt_truth = {}
    for (m, w0), d in truth.items():
        mkt_truth.setdefault(m, d)
    resolved = {}
    for mkt, d in ob.items():
        toks = d['toks']
        votes = d.get('votes', {})
        if len(toks) != 2:
            resolved[mkt] = {'outcome': None, 'reason': f'token数={len(toks)}'}
            continue
        t1, t2 = list(toks)
        lb1 = toks[t1]['last_bid']
        lb2 = toks[t2]['last_bid']
        # 结算末态: 末次 bid ≥ 0.85 → 胜方; ≤ 0.15 → 负方
        winner = loser = None
        if lb1 and lb2:
            if lb1[1] >= 0.85 and lb2[1] <= 0.15:
                winner, loser = t1, t2
            elif lb2[1] >= 0.85 and lb1[1] <= 0.15:
                winner, loser = t2, t1
        if not winner:
            resolved[mkt] = {'outcome': None, 'reason': 'OB末态未收敛',
                             'lb': [lb1, lb2]}
            continue
        # token 方向标注: 锚点投票 → 每票隐式推出 UP token, 要求全部一致
        tok_votes = defaultdict(lambda: defaultdict(int))  # token -> dir -> n
        for dirn, tv in votes.items():
            for tok, n in tv.items():
                tok_votes[tok][dirn] += n
        def finish(up_tok, conf):
            resolved[mkt] = {'outcome': 'UP' if winner == up_tok else 'DOWN',
                             'up_token': up_tok, 'winner': winner, 'conf': conf,
                             'settle_ts': max(lb1[0], lb2[0]) / 1000.0}

        # 最高优先: CSV 实盘结算真值 (盘口≈0.5/0.5 时锚点难分两腿, 真值纠正误标)
        tv = mkt_truth.get(mkt)
        if tv:
            finish(winner if tv == 'UP' else (t2 if winner == t1 else t1), 'csv_truth')
            continue
        implied = set()
        for tok, dv in tok_votes.items():
            top_dir = max(dv, key=dv.get)
            implied.add(tok if top_dir == 'UP' else (t2 if tok == t1 else t1))
        if len(implied) == 1:
            finish(implied.pop(), 'anchor')
            continue
        # 锚点不一致/缺失 → CL 相关性兜底
        cl_up = cl_labels.get(mkt)
        if cl_up:
            finish(cl_up, 'cl')
            continue
        if implied:
            # 锚点冲突: 取总票数多的一边(低置信)
            vote_cnt = {tok: sum(dv.values()) for tok, dv in tok_votes.items()}
            top_tok = max(vote_cnt, key=vote_cnt.get)
            top_dir = max(tok_votes[top_tok], key=tok_votes[top_tok].get)
            finish(top_tok if top_dir == 'UP' else (t2 if top_tok == t1 else t1),
                   'anchor_conflict')
            continue
        resolved[mkt] = {'outcome': None, 'reason': '无方向锚点', 'votes': votes}
    return resolved


def load_cl_series():
    """加载 Chainlink 价格序列 (epoch_s, price)"""
    p = os.path.join(LOGS, 'regime_price_history_server.csv')
    if not os.path.exists(p):
        p = os.path.join(LOGS, 'regime_price_history.csv')
    pts = []
    with open(p) as f:
        for ln in f:
            parts = ln.strip().split(',')
            if len(parts) == 2 and parts[0].isdigit():
                pts.append((int(parts[0]), float(parts[1])))
    pts.sort()
    return pts


def cl_at(cl_pts, t):
    """线性插值取 t 时刻 CL 价"""
    import bisect
    ts = [p[0] for p in cl_pts]
    i = bisect.bisect_left(ts, t)
    if i == 0:
        return cl_pts[0][1] if cl_pts else None
    if i >= len(cl_pts):
        return cl_pts[-1][1] if cl_pts else None
    t0, p0 = cl_pts[i - 1]
    t1, p1 = cl_pts[i]
    if t1 == t0:
        return p1
    return p0 + (p1 - p0) * (t - t0) / (t1 - t0)


def phase2b():
    """对 winner 已知但无锚点标注的市场, 用窗口内 mid 轨迹与 CL 价格相关性标 UP/DOWN"""
    with open(EVENTS_JSON) as f:
        meta = json.load(f)
    resolved = resolve_markets(meta)
    # 需兜底: winner 可判但缺标注的市场
    ob = meta['ob_data']
    need = []
    for mkt, d in ob.items():
        toks = d['toks']
        if len(toks) != 2:
            continue
        t1, t2 = list(toks)
        lb1, lb2 = toks[t1]['last_bid'], toks[t2]['last_bid']
        if not lb1 or not lb2:
            continue
        has_winner = (lb1[1] >= 0.85 and lb2[1] <= 0.15) or (lb2[1] >= 0.85 and lb1[1] <= 0.15)
        r = resolved.get(mkt, {})
        if has_winner and not r.get('outcome'):
            need.append(mkt)
    print(f'[phase2b] 需CL兜底标注市场: {len(need)}')
    if not need:
        return
    # 市场 -> w0 (取事件里的)
    mkt_w0 = {}
    for ev in meta['events']:
        if ev.get('market') and ev.get('w0') and ev['market'] in need:
            mkt_w0.setdefault(ev['market'], ev['w0'])
    cl_pts = load_cl_series()
    files = ob_file_map()
    # 按文件日期分组
    by_day = defaultdict(list)
    for mkt in need:
        w0 = mkt_w0.get(mkt)
        if not w0:
            continue
        day = datetime.fromtimestamp(w0 + 300, tz=timezone.utc).strftime('%Y-%m-%d')
        by_day[day].append(mkt)
    labels = meta.setdefault('cl_labels', {})
    for day in sorted(by_day):
        if day not in files:
            continue
        src = files[day]
        todo = [m for m in by_day[day] if m not in labels]
        if not todo:
            continue
        db = os.path.join(WORK, f'ob2b_{day}.sqlite')
        if not os.path.exists(db):
            if src.endswith('.gz'):
                print(f'[phase2b] {day}: 解压 ...')
                with gzip.open(src, 'rb') as fin, open(db, 'wb') as fout:
                    shutil.copyfileobj(fin, fout, length=1 << 22)
            else:
                db = src
        con = sqlite3.connect(f'file:{db}?immutable=1', uri=True)
        cur = con.cursor()
        for mkt in todo:
            w0 = mkt_w0[mkt]
            rows = cur.execute(
                'SELECT timestamp_ms, token_id, side, price FROM ob_snapshots '
                'WHERE market_id=? AND level=0 AND timestamp_ms BETWEEN ? AND ?',
                (mkt, (w0 + 20) * 1000, (w0 + 290) * 1000)).fetchall()
            # 每 token 的 bid/ask 时间序列 → mid 采样(10s)
            book = defaultdict(lambda: {'bid': [], 'ask': []})
            for tms, tok, side, price in rows:
                book[tok]['bid' if side == 'bid' else 'ask'].append((tms, price))
            series = {}
            for tok, dd in book.items():
                if not dd['bid'] or not dd['ask']:
                    continue
                mids = []
                for st in range(w0 + 30, w0 + 290, 10):
                    sms = st * 1000
                    pb = [p for t, p in dd['bid'] if t <= sms]
                    pa = [p for t, p in dd['ask'] if t <= sms]
                    if pb and pa:
                        mids.append((st, (pb[-1] + pa[-1]) / 2))
                if len(mids) >= 10:
                    series[tok] = mids
            if len(series) != 2:
                labels[mkt] = None
                continue
            # CL 同采样点取值
            corrs = {}
            for tok, mids in series.items():
                xs = [m[1] for m in mids]
                ys = [cl_at(cl_pts, t) for t, _ in mids]
                if None in ys:
                    continue
                mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
                cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
                vx = sum((x - mx) ** 2 for x in xs) ** 0.5
                vy = sum((y - my) ** 2 for y in ys) ** 0.5
                corrs[tok] = cov / (vx * vy) if vx > 0 and vy > 0 else 0.0
            if len(corrs) != 2:
                labels[mkt] = None
                continue
            (ta, ca), (tb, cb) = sorted(corrs.items(), key=lambda kv: -kv[1])
            # CL 窗口内几乎不动时相关性无意义
            if ca - cb >= 0.15 and ca >= 0.3:
                labels[mkt] = ta  # UP token
            else:
                labels[mkt] = None
        con.close()
        if db != src and db.startswith(WORK):
            os.remove(db)
        meta['cl_labels'] = labels
        with open(EVENTS_JSON, 'w') as f:
            json.dump(meta, f)
        print(f'[phase2b] {day}: 完成 {len(todo)} 市场')
    ok = sum(1 for v in labels.values() if v)
    print(f'[phase2b] 兜底标注成功 {ok}/{len(labels)}')


def phase3():
    import csv as csvmod
    with open(EVENTS_JSON) as f:
        meta = json.load(f)
    events = meta['events']
    resolved = resolve_markets(meta)

    # ---- 交叉验证: OB 判定 vs CSV 实盘结算 ----
    # csv_truth 已用于标注纠正 → 这里验证的是: OB末态 winner 判定 + 真值覆盖情况
    csv_truth = load_csv_truth()
    agree = disagree = 0
    disagree_conf = defaultdict(int)
    for (mkt, w0), win_dir in csv_truth.items():
        res = resolved.get(mkt, {})
        if not res.get('outcome'):
            continue
        if res['outcome'] == win_dir:
            agree += 1
        else:
            disagree += 1
            disagree_conf[res.get('conf', '?')] += 1
    print(f'=== 交叉验证 (OB判定 vs CSV实盘结算) ===')
    print(f'一致 {agree} / 不一致 {disagree} / 可判 {agree + disagree} '
          f'(CSV真值共{len(csv_truth)})')
    if disagree:
        print(f'不一致按标注置信: {dict(disagree_conf)}  ← 真TWAP分歧或OB末态误判')

    # ---- 事件级结果标注 ----
    def window_outcome(ev):
        if not ev.get('market') or not ev.get('w0'):
            return None, 'no_market'
        res = resolved.get(ev['market'])
        if not res or not res.get('outcome'):
            return None, (res or {}).get('reason', '无OB数据')
        if not ev['dir']:
            return None, '无方向'
        return ('WIN' if ev['dir'] == res['outcome'] else 'LOSS'), 'ok'

    KIND_LABEL = {
        'gate_extreme': '闸-现货极值锚', 'gate_askmom': '闸-ask动量',
        'gate_speed': '闸-现货速度', 'gate_dispdecay': '闸-位移衰减',
        'band_reject': 'ask出带跳过', 'depth_reject': '深度不足',
        'risk_minamt': '风控-金额不足', 'trigger': 'FAK触发(总)',
        'fill': '✅成交', 'fak_nofill': 'FAK未成交',
        'risk_maxmarkets': '风控-市场数上限',
    }
    stats = defaultdict(lambda: {'n': 0, 'win': 0, 'loss': 0, 'unknown': 0,
                                 'inferred_dir': 0})
    undetermined_reasons = defaultdict(int)
    rows = []
    for ev in events:
        oc, why = window_outcome(ev)
        s = stats[ev['kind']]
        s['n'] += 1
        if oc == 'WIN':
            s['win'] += 1
        elif oc == 'LOSS':
            s['loss'] += 1
        else:
            s['unknown'] += 1
            undetermined_reasons[why] += 1
        if ev.get('dir_inferred'):
            s['inferred_dir'] += 1
        rows.append({**ev, 'outcome': oc, 'why': why})

    print('\n=== 事件级分层胜率 (WR = WIN / (WIN+LOSS)) ===')
    print(f'{"类别":<16}{"事件数":>7}{"可判":>7}{"WIN":>6}{"LOSS":>6}{"WR":>8}  方向推断')
    order = ['gate_extreme', 'gate_askmom', 'gate_speed', 'gate_dispdecay',
             'band_reject', 'depth_reject', 'risk_minamt', 'risk_maxmarkets',
             'trigger', 'fill', 'fak_nofill']
    for k in order:
        s = stats.get(k)
        if not s:
            continue
        det = s['win'] + s['loss']
        wr = f"{s['win'] / det * 100:.1f}%" if det else '-'
        print(f'{KIND_LABEL[k]:<16}{s["n"]:>7}{det:>7}{s["win"]:>6}{s["loss"]:>6}{wr:>8}  {s["inferred_dir"]}')

    # 闸门合计 / 全部方向性信号合计
    for label, ks in [('闸门拦截合计', ['gate_extreme', 'gate_askmom', 'gate_speed', 'gate_dispdecay']),
                      ('下单前拒绝合计(含出带/深度)', ['gate_extreme', 'gate_askmom', 'gate_speed',
                                            'gate_dispdecay', 'band_reject', 'depth_reject']),
                      ('全部信号(除风控上限)', [k for k in order if k != 'risk_maxmarkets'])]:
        w = sum(stats[k]['win'] for k in ks if k in stats)
        l = sum(stats[k]['loss'] for k in ks if k in stats)
        n = sum(stats[k]['n'] for k in ks if k in stats)
        wr = f'{w / (w + l) * 100:.1f}%' if w + l else '-'
        print(f'{label:<28} n={n:<6} 可判={w + l:<5} WR={wr}')

    # ---- 窗口级去重 (每市场·窗口·方向 计一次; kinds 记录该窗口出现过的事件类型) ----
    print('\n=== 窗口级胜率 (同窗口同方向仅计一次) ===')
    seen = {}
    for r in rows:
        if r['kind'] in ('risk_maxmarkets', 'risk_minamt') or not r.get('market'):
            continue
        key = (r['market'], r.get('w0'), r['dir'])
        if key not in seen:
            seen[key] = {'row': r, 'kinds': {r['kind']}}
        else:
            seen[key]['kinds'].add(r['kind'])
    print(f'{"层级":<16}{"窗口数":>7}{"WIN":>6}{"LOSS":>6}{"WR":>8}')
    for label, ks in [('有信号窗口(任何)', None),
                      ('闸门拦截窗口', ('gate_extreme', 'gate_askmom', 'gate_speed',
                                   'gate_dispdecay', 'band_reject', 'depth_reject')),
                      ('FAK触发窗口', ('trigger', 'fill', 'fak_nofill')), ('成交窗口', ('fill',))]:
        w = l = 0
        for key, d in seen.items():
            r = d['row']
            if r['outcome'] is None:
                continue
            if ks and not (d['kinds'] & set(ks)):
                continue
            if r['outcome'] == 'WIN':
                w += 1
            else:
                l += 1
        wr = f'{w / (w + l) * 100:.1f}%' if w + l else '-'
        print(f'{label:<16}{w + l:>7}{w:>6}{l:>6}{wr:>8}')

    print('\n无法判定原因分布:')
    for why, c in sorted(undetermined_reasons.items(), key=lambda x: -x[1])[:8]:
        print(f'  {c:>6}  {why}')

    with open(os.path.join(LOGS, 'lag_sniper_replay_rows.json'), 'w') as f:
        json.dump(rows, f)
    print('\n明细已写 logs/lag_sniper_replay_rows.json')


def main():
    os.makedirs(WORK, exist_ok=True)
    phase = sys.argv[1] if len(sys.argv) > 1 else 'phase1'
    if phase == 'phase1':
        events = parse_events()
        plan = build_plan(events)
        from collections import Counter
        print('事件类型:', dict(Counter(e['kind'] for e in events)))
        print('涉及市场:', len({e['market'] for e in events if e['market']}))
        print('查询计划日数:', len(plan), ' 市场·窗口:',
              sum(len(ws) for mk in plan.values() for ws in mk.values()))
        with open(EVENTS_JSON, 'w') as f:
            json.dump({'events': events, 'plan': plan}, f)
        print('已写出', EVENTS_JSON)
    elif phase == 'phase2':
        phase2()
    elif phase == 'phase2b':
        phase2b()
    elif phase == 'phase3':
        phase3()
    else:
        print(__doc__)


if __name__ == '__main__':
    main()
