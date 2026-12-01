# -*- coding: utf-8 -*-
"""补 lu_history 缺失日期 + 交易日历工具"""
import json
import os
import time
import urllib.request

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, 'out')
UA = {'User-Agent': 'Mozilla/5.0'}
ZTP = ('https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989'
       '&dpt=wz.ztzt&Pageindex=0&pagesize=800&sort=fbt%3Aasc&date=')


def get(u, tries=3):
    for i in range(tries):
        try:
            return urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=20).read().decode()
        except Exception:
            time.sleep(0.6 * (i + 1))
    return None


def fill_history():
    p = os.path.join(OUT, 'lu_history.csv')
    h = pd.read_csv(p, parse_dates=['date']).set_index('date')['cnt']
    last = h.index.max()
    today = pd.Timestamp.now().normalize()
    added = []
    d = last + pd.Timedelta(days=1)
    while d < today:          # 只补到昨天，今天的数据等收盘后 sync 写入
        if d.weekday() < 5:
            t = get(ZTP + d.strftime('%Y%m%d'))
            if t:
                try:
                    n = (json.loads(t).get('data') or {}).get('tc')
                    if n:
                        h.loc[d] = int(n)
                        added.append((d.date(), n))
                except Exception:
                    pass
            time.sleep(0.2)
        d += pd.Timedelta(days=1)
    h = h.sort_index()
    h.rename('cnt').reset_index().to_csv(p, index=False)
    print('补充 %d 天: %s' % (len(added), added))
    return h


def trading_days(n=10):
    """最近 n 个交易日：东财指数日线，失败则回退本地 lu_history"""
    import os
    u = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.000001'
         '&fields1=f1&fields2=f51&klt=101&fqt=0&end=20500101&lmt=%d' % (n + 2))
    t = get(u)
    if t:
        try:
            kl = (json.loads(t).get('data') or {}).get('klines') or []
            if kl:
                return [pd.Timestamp(x.split(',')[0]) for x in kl]
        except Exception:
            pass
    # 本地兜底
    p = os.path.join(OUT, 'lu_history.csv')
    if os.path.exists(p):
        h = pd.read_csv(p, parse_dates=['date'])
        return list(h['date'].tail(n))
    return []


if __name__ == '__main__':
    h = fill_history()
    print('\n最后 8 天:')
    print(h.tail(8).to_string())
    td = trading_days(6)
    print('\n最近交易日: %s' % [str(x.date()) for x in td])
    today = pd.Timestamp.now().normalize()
    prev = [x for x in td if x < today]
    print('上一交易日: %s' % (prev[-1].date() if prev else '?'))
