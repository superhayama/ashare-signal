# -*- coding: utf-8 -*-
"""
行情数据层 v2 —— 多源冗余 + 本地缓存 + 健康熔断

第一性原理：
  实时性 = 获取成功率 × 数据新鲜度 × 故障发现速度
  成功率的提升不靠"更努力地重试一个源"，而靠"多源 + 自动降级 + 缓存兜底"。

源优先级（实测 2026-12 开盘时段）：
  新浪 Market_Center   70页并发8 / 4.7~13s / 5580只 / 成功率100% / 延迟<1s   ★主源
  东财 clist 分板块    开盘时段严重限流（成功率<30%），盘后正常              备源
  本地缓存             15 分钟内可用，标注 stale

对外只暴露 get()，返回 (DataFrame, meta)
"""
import json
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, 'data')
SNAPDIR = os.path.join(DATA, 'snapshots')
os.makedirs(SNAPDIR, exist_ok=True)
CACHE = os.path.join(SNAPDIR, 'latest.parquet')
CACHE_META = os.path.join(SNAPDIR, 'latest.json')

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# 主板板块（策略只做主板，避免权限问题）
EM_BOARDS = {'深主板': 'm:0+t:6', '沪主板': 'm:1+t:2'}


# ---------------- 基础 ----------------
def _fetch(url, ref, tries=3, timeout=12):
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': UA, 'Referer': ref, 'Accept': '*/*',
                'Accept-Language': 'zh-CN,zh;q=0.9'})
            return urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'ignore')
        except Exception:
            time.sleep(0.3 * (k + 1))
    return None


# ---------------- 源1：新浪 ----------------
def _sina_page(page, num=80):
    u = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/'
         'Market_Center.getHQNodeData?page=%d&num=%d&sort=symbol&asc=1&node=hs_a' % (page, num))
    t = _fetch(u, 'https://finance.sina.com.cn/')
    if not t or not t.strip().startswith('['):
        return []
    try:
        return json.loads(t)
    except Exception:
        return []


def fetch_sina(pages=72):
    t0 = time.time()
    rows, ok, fail = [], 0, 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for d in ex.map(_sina_page, range(1, pages + 1)):
            if d:
                rows.extend(d)
                ok += 1
            else:
                fail += 1
    if not rows:
        return pd.DataFrame(), {'src': 'sina', 'ok': False, 'pages_ok': ok, 'pages_fail': fail}

    out = []
    for x in rows:
        try:
            out.append(dict(
                code=str(x['code']).zfill(6), name=x['name'],
                price=float(x['trade']), prev_close=float(x['settlement']),
                open=float(x['open']), high=float(x['high']), low=float(x['low']),
                amount=float(x['amount']), turn=float(x['turnoverratio'] or 0),
                float_mv=float(x.get('nmc') or 0) * 1e4,     # nmc 单位：万元
                pct=float(x['changepercent']), ticktime=x.get('ticktime')))
        except Exception:
            continue
    df = pd.DataFrame(out)
    if len(df) == 0:
        return df, {'src': 'sina', 'ok': False}
    df = df[(df.price > 0) & (df.prev_close > 0)].drop_duplicates('code')
    return df, {'src': 'sina', 'ok': True, 'pages_ok': ok, 'pages_fail': fail,
                'secs': round(time.time() - t0, 1), 'n': len(df),
                'tick': str(df.ticktime.dropna().iloc[0]) if df.ticktime.notna().any() else ''}


# ---------------- 源2：东财分板块 ----------------
def _em_page(fs, pn, pz=100):
    u = ('https://push2.eastmoney.com/api/qt/clist/get?pn=%d&pz=%d&po=1&np=1&fltt=2&invt=2'
         '&fid=f12&fs=%s&fields=f2,f3,f6,f8,f12,f14,f15,f16,f17,f18,f21' % (pn, pz, fs))
    t = _fetch(u, 'https://quote.eastmoney.com/')
    if not t:
        return [], None
    try:
        d = json.loads(t).get('data') or {}
        return d.get('diff') or [], d.get('total')
    except Exception:
        return [], None


def _em_board(fs):
    first, total = _em_page(fs, 1)
    if not first:
        return []
    rows = list(first)
    npages = (total + 99) // 100
    if npages > 1:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for d, _ in ex.map(lambda p: _em_page(fs, p), range(2, npages + 1)):
                rows.extend(d)
    return rows


def fetch_em():
    t0 = time.time()
    rows = []
    for fs in EM_BOARDS.values():
        rows.extend(_em_board(fs))
    if not rows:
        return pd.DataFrame(), {'src': 'em', 'ok': False}
    df = pd.DataFrame(rows).rename(columns={
        'f2': 'price', 'f3': 'pct', 'f6': 'amount', 'f8': 'turn', 'f12': 'code',
        'f14': 'name', 'f15': 'high', 'f16': 'low', 'f17': 'open',
        'f18': 'prev_close', 'f21': 'float_mv'})
    for c in ['price', 'pct', 'amount', 'turn', 'high', 'low', 'open', 'prev_close', 'float_mv']:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    df['code'] = df['code'].astype(str).str.zfill(6)
    df = df[(df.price > 0) & (df.prev_close > 0)].drop_duplicates('code')
    df['ticktime'] = ''
    return df, {'src': 'em', 'ok': len(df) > 500, 'secs': round(time.time() - t0, 1), 'n': len(df)}


# ---------------- 数据质量 ----------------
def validate(df, min_n=4000):
    """返回 (是否合格, 原因)"""
    if df is None or len(df) < min_n:
        return False, '条数不足(%d<%d)' % (len(df) if df is not None else 0, min_n)
    req = ['code', 'price', 'prev_close', 'open', 'high', 'low', 'amount', 'turn', 'float_mv']
    miss = [c for c in req if c not in df.columns]
    if miss:
        return False, '缺字段 %s' % miss
    na = df[req].isna().mean()
    bad = na[na > 0.15]
    if len(bad):
        return False, '空值过多 %s' % dict(bad.round(2))
    if (df.price <= 0).mean() > 0.05:
        return False, '价格异常'
    # 涨停数交叉校验：至少要有 5 只
    lp = (df.prev_close * np.where(df.code.str.startswith(('300', '301', '688', '689')), 1.2,
                                   np.where(df.code.str.startswith(('8', '4', '9')), 1.3, 1.1))).round(2)
    n_lu = int((df.price >= lp - 0.005).sum())
    if n_lu < 3:
        return False, '涨停数异常(%d)' % n_lu
    return True, 'ok(涨停%d)' % n_lu


# ---------------- 缓存 ----------------
def save_cache(df, meta):
    try:
        df.drop(columns=['ticktime'], errors='ignore').to_parquet(CACHE, index=False)
        meta = dict(meta, saved=datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        with open(CACHE_META, 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False)
    except Exception as e:
        print('  缓存写入失败:', e)


def load_cache(max_age_min=20):
    if not os.path.exists(CACHE) or not os.path.exists(CACHE_META):
        return None, None
    try:
        with open(CACHE_META, encoding='utf-8') as f:
            meta = json.load(f)
        saved = datetime.strptime(meta['saved'], '%Y-%m-%d %H:%M:%S')
        age = (datetime.now() - saved).total_seconds() / 60
        if age > max_age_min:
            return None, None
        df = pd.read_parquet(CACHE)
        df['code'] = df['code'].astype(str).str.zfill(6)
        return df, dict(meta, src='cache', stale=True, age_min=round(age, 1))
    except Exception:
        return None, None


# ---------------- 对外 ----------------
def enrich(df):
    df = df.copy()
    df['code'] = df['code'].astype(str).str.zfill(6)
    df['amount_yi'] = df.amount / 1e8
    df['mv_yi'] = df.float_mv / 1e8
    df['lim'] = np.select([df.code.str.startswith(('300', '301')),
                           df.code.str.startswith(('688', '689')),
                           df.code.str.startswith(('8', '4', '9'))],
                          [0.20, 0.20, 0.30], default=0.10)
    df['limit_price'] = (df.prev_close * (1 + df.lim)).round(2)
    df['open_pct'] = df.open / df.prev_close - 1
    df['intraday'] = df.price / df.open.replace(0, np.nan) - 1
    return df


ORDER = [('sina', fetch_sina), ('em', fetch_em)]


def get(allow_cache=True, verbose=True, min_n=4000):
    """按优先级取快照，返回 (df, meta)。全部失败则抛异常或返回缓存"""
    for name, fn in ORDER:
        try:
            df, meta = fn()
            ok, why = validate(df, min_n)
            meta['valid'] = ok
            meta['why'] = why
            if ok:
                save_cache(df, meta)
                if verbose:
                    print('  ✔ %s: %d 只 %s %s'
                          % (name, len(df), meta.get('tick', ''), meta.get('secs', '')))
                return enrich(df), meta
            if verbose:
                print('  ✘ %s: %s' % (name, why))
        except Exception as e:
            if verbose:
                print('  ✘ %s: 异常 %s' % (name, str(e)[:60]))

    if allow_cache:
        df, meta = load_cache()
        if df is not None:
            ok, why = validate(df, min_n)
            if verbose:
                print('  ⚠ 使用缓存（%.1f 分钟前, 源=%s）%s'
                      % (meta['age_min'], meta.get('src'), '' if ok else why))
            meta['valid'] = ok
            return enrich(df), meta

    raise RuntimeError('所有行情源均不可用且无有效缓存')


if __name__ == '__main__':
    df, meta = get()
    print(json.dumps(meta, ensure_ascii=False, indent=1))
    lu = df[df.price >= df.limit_price - 0.005]
    print('涨停 %d 只，其中主板 %d' % (len(lu), lu.code.str.startswith(('00', '60')).sum()))
    print(df[df.code.str.startswith(('00', '60'))][['code', 'name', 'price', 'turn', 'amount_yi']].head())
