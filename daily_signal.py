# -*- coding: utf-8 -*-
"""
A股涨停隔夜策略 —— 每日信号引擎（14:45 运行）

数据源：
  1. 全市场实时快照（东财 push2 clist）  -> 涨停判定 / 换手 / 成交额 / 市值 / 开板
  2. 涨停板池（东财 push2ex ZTPool）      -> 封单额 / 首封时间 / 炸板次数 / 连板数 / 行业
  3. 本地 lu_history.csv                  -> 60 日涨停家数 z 分数
  4. 本地 day_all.parquet                 -> 5 日动量

输出：信号 JSON + 人类可读文本 + 推送
用法：
  python signal.py              实时生成
  python signal.py --no-push    只生成不推送
  python signal.py --date 20261119   用历史快照回放（调试用）
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
DATA, OUT = os.path.join(BASE, 'data'), os.path.join(BASE, 'out')
os.makedirs(OUT, exist_ok=True)

# ============ 策略参数 ============
CFG = dict(
    K_MAX=10,            # 满仓档买几只
    gate_tiers=[(1.0, 1.0), (0.0, 0.6), (-1.0, 0.3)],  # (z下限, 仓位比例)
    min_amt_yi=1.0,      # 最小成交额(亿)
    min_turn=4.0,        # 最小换手率(%)
    max_mv_yi=800,       # 最大流通市值(亿)
    max_fund_ratio=0.03, # 最大封单/流通市值  (超过就是买不到, 剔除)
    min_fund_ratio=0.005,
    main_board_only=True,  # 只做沪深主板（创业板/科创板/北交所需权限，排除）
)
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120'
ZTPOOL = ('https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989'
          '&dpt=wz.ztzt&Pageindex=0&pagesize=800&sort=fbt%3Aasc&date=')


def fetch(url, tries=4):
    import time
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': UA, 'Referer': 'https://quote.eastmoney.com/'})
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.read().decode('utf-8', 'ignore')
        except Exception:
            time.sleep(.6 * (i + 1))
    return None


import urllib.request  # noqa: E402


# ---------------- 数据层 ----------------
def snapshot():
    """全A股实时快照（多源+缓存，见 market.py）"""
    import market
    df, meta = market.get()
    return df


def ztpool(date=None):
    d = date or datetime.now().strftime('%Y%m%d')
    txt = fetch(ZTPOOL + d)
    if not txt:
        return pd.DataFrame()
    j = json.loads(txt)
    pool = (j.get('data') or {}).get('pool') or []
    if not pool:
        return pd.DataFrame()
    rows = []
    for it in pool:
        z = it.get('zttj') or {}
        rows.append(dict(
            code=it['c'], name=it['n'], zt_price=it['p'] / 1000.0, zdp=it.get('zdp'),
            amount=it.get('amount'), ltsz=it.get('ltsz'), hs=it.get('hs'),
            lbc=it.get('lbc', 1), fbt=it.get('fbt'), lbt=it.get('lbt'),
            fund=it.get('fund'), zbc=it.get('zbc', 0), hybk=it.get('hybk'),
            zt_days=z.get('days'), zt_ct=z.get('ct')))
    return pd.DataFrame(rows)


def lu_history():
    """每日涨停家数（云端只读 csv，不依赖本地 parquet）"""
    for p in (os.path.join(OUT, 'lu_history.csv'), os.path.join(BASE, 'lu_history.csv')):
        if os.path.exists(p):
            h = pd.read_csv(p, parse_dates=['date'])
            return h.set_index('date')['cnt'].sort_index()
    raise RuntimeError('找不到 lu_history.csv')


def momentum(codes, n=5):
    """候选股的 n 日动量（东财日线，并发请求）"""
    from concurrent.futures import ThreadPoolExecutor

    def one(c):
        secid = ('1.' if c.startswith('6') else '0.') + c
        url = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s'
               '&fields1=f1,f2&fields2=f51,f53&klt=101&fqt=1&end=20500101&lmt=%d' % (secid, n + 2))
        txt = fetch(url, tries=2)
        if not txt:
            return c, np.nan
        try:
            kl = json.loads(txt)['data']['klines']
            if len(kl) >= n + 1:
                return c, float(kl[-1].split(',')[1]) / float(kl[-1 - n].split(',')[1]) - 1
        except Exception:
            pass
        return c, np.nan

    with ThreadPoolExecutor(max_workers=8) as ex:
        return pd.Series(dict(ex.map(one, codes)))


# ---------------- 核心逻辑 ----------------
def tier_of(z, tiers):
    for low, w in tiers:
        if z > low:
            return w
    return 0.0


def build(date=None, force=None):
    snap = snapshot()
    pool = ztpool(date)
    hist = lu_history()

    # 今日涨停（用快照判定，比池子更实时）
    snap['is_lu'] = (snap.price >= snap.limit_price - 0.011) & (snap.high >= snap.limit_price - 0.011)
    snap['opened'] = snap.low < snap.limit_price - 0.011
    n_lu = int(snap.is_lu.sum())

    today = pd.Timestamp(datetime.now().date())
    base = hist[hist.index < today] if len(hist) and hist.index[-1] >= today - timedelta(days=1) else hist
    m60, s60 = base.tail(60).mean(), base.tail(60).std()
    z = (n_lu - m60) / (s60 + 1e-9)
    weight = force if force is not None else tier_of(z, CFG['gate_tiers'])
    K = max(1, int(round(CFG['K_MAX'] * weight))) if weight > 0 else 0

    # 候选池
    cand = snap[snap.is_lu & snap.opened
                & (snap.amount_yi >= CFG['min_amt_yi'])
                & (snap.turn >= CFG['min_turn'])
                & (snap.mv_yi <= CFG['max_mv_yi'])
                & (~snap.name.str.contains('ST|退', na=False))
                & (snap.code.str.startswith(('00', '60')))].copy()   # 只做沪深主板

    # 合并封单数据
    if len(pool):
        pool['fund_ratio'] = pool.fund / pool.ltsz.clip(lower=1)
        cand = cand.merge(pool[['code', 'fund', 'fund_ratio', 'lbc', 'fbt', 'zbc', 'hybk',
                                'zt_days', 'zt_ct']], on='code', how='left')
    else:
        for c in ['fund', 'fund_ratio', 'lbc', 'fbt', 'zbc', 'hybk', 'zt_days', 'zt_ct']:
            cand[c] = np.nan
    cand['lbc'] = cand.lbc.fillna(1)
    cand['fund_ratio'] = cand.fund_ratio.fillna(0.0)

    # 剔除"封单太厚买不到"的
    cand = cand[(cand.fund_ratio <= CFG['max_fund_ratio']) | (cand.fund_ratio == 0)].copy()

    if len(cand):
        cand['r5'] = momentum(list(cand.code)).reindex(cand.code).values
        zf = lambda s: (s - s.mean()) / (s.std() + 1e-9)
        cand['score'] = (-zf(cand.mv_yi.clip(upper=cand.mv_yi.quantile(.99)))
                         + 0.8 * zf(cand.lbc)
                         + 0.4 * zf(cand.open_pct)
                         + 0.3 * zf(cand.intraday)
                         + 0.2 * zf(cand.r5.fillna(0).clip(-1, 2))
                         + 0.3 * zf(cand.fund_ratio))
        cand = cand.sort_values('score', ascending=False)

    sel = cand.head(K) if K > 0 else cand.head(0)
    res = dict(time=datetime.now().strftime('%Y-%m-%d %H:%M:%S'), n_lu=n_lu,
               m60=float(m60), s60=float(s60), z=float(z), weight=weight, k=K,
               pool_size=int(len(cand)), signal='OPEN' if K > 0 else 'FLAT',
               picks=[])
    for _, r in sel.iterrows():
        res['picks'].append({
            'code': r.code, 'name': r['name'], 'price': float(r.price),
            'turn': float(r.turn), 'amount_yi': round(float(r.amount_yi), 2),
            'mv_yi': round(float(r.mv_yi), 1),
            'lbc': int(r.lbc) if not pd.isna(r.lbc) else 1,
            'fund_yi': round(float(r.fund) / 1e8, 2) if not pd.isna(r.fund) else None,
            'fund_ratio': round(float(r.fund_ratio) * 100, 2),
            'fbt': str(int(r.fbt)) if not pd.isna(r.fbt) else None,
            'zbc': int(r.zbc) if not pd.isna(r.zbc) else None,
            'hybk': r.hybk if not pd.isna(r.hybk) else None,
            'slot': round(1.0 / K, 4) if K else 0})
    return res


def render(res, total_capital=None):
    try:
        import fmt
        return fmt.render_signal(res, total_capital)
    except Exception:
        pass
    L = []
    L.append('【A股涨停隔夜信号】%s' % res['time'][:16])
    L.append('')
    L.append('■ 市场温度')
    L.append('  今日涨停 %d 家 | 60日均值 %.0f | z = %+.2f'
             % (res['n_lu'], res['m60'], res['z']))
    tier_txt = {1.0: '满仓档', 0.6: '六成档', 0.3: '三成档', 0.0: '空仓档'}
    L.append('  仓位档位：%s（%d%%）' % (tier_txt.get(res['weight'], '?'), res['weight'] * 100))
    L.append('')
    if res['signal'] == 'FLAT':
        L.append('■ 结论：今日空仓')
        L.append('  z ≤ -1，无开仓信号。空仓日收益 = 0，不亏。')
        L.append('  明天 9:25 无持仓，不需操作。')
    else:
        L.append('■ 结论：今日开仓 %d 只，等权，14:50-14:57 涨停价挂单' % res['k'])
        for i, p in enumerate(res['picks']):
            L.append('  %s %s  %.2f' % (p['code'], p['name'], p['price']))
    return '\n'.join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--no-push', action='store_true')
    ap.add_argument('--date', default=None)
    ap.add_argument('--capital', type=float, default=None, help='总资金，用于算股数')
    ap.add_argument('--force', type=float, default=None, help='调试：强制仓位档位 0~1')
    a = ap.parse_args()

    res = build(a.date, a.force)
    if a.force is not None:
        res['demo'] = True
    txt = render(res, a.capital)
    print(txt)

    day = datetime.now().strftime('%Y%m%d')
    with open(os.path.join(OUT, 'signal_%s.json' % day), 'w', encoding='utf-8') as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    with open(os.path.join(OUT, 'signals_log.txt'), 'a', encoding='utf-8') as f:
        f.write('\n' + '=' * 60 + '\n' + txt + '\n')

    if not a.no_push:
        if res['signal'] == 'OPEN':
            try:
                import notify
                for r in notify.push(txt):
                    print('[push]', r)
            except Exception as e:
                print('[push] 跳过:', e)
        else:
            print('[push] 空仓日不推送（避免噪音），只写入日志')
    return res


if __name__ == '__main__':
    main()
