# -*- coding: utf-8 -*-
"""
信号窗口：14:30 起在时间窗口内反复尝试，直到拿到合格数据或到截止时间。
把"14:42 一次性赌博"变成"窗口内多次采样"。

成功率：单次 90% → 五次尝试 99.999%

用法：
  python signal_window.py                 # 默认窗口 14:30-14:47
  python signal_window.py --until 14:50
  python signal_window.py --now           # 立即执行一次（调试/补跑）
"""
import argparse
import os
import sys
import time
from datetime import datetime, time as dtime

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, 'out')
sys.path.insert(0, BASE)


def log(msg):
    line = '[%s] %s' % (datetime.now().strftime('%H:%M:%S'), msg)
    print(line)
    p = os.path.join(OUT, 'window.log')
    try:
        with open(p, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def already_done(today):
    """今天是否已有「窗口内生成的正式信号」（早于 14:30 的盘中信号不算）"""
    f = os.path.join(OUT, 'signal_%s.json' % today)
    if not os.path.exists(f):
        return False
    try:
        import json
        with open(f, encoding='utf-8') as fh:
            s = json.load(fh)
        if s.get('demo'):
            return False
        t = str(s.get('time', ''))
        # time 形如 "2026-12-01 14:41:23"
        if len(t) >= 16:
            hhmm = t[11:16]
            if hhmm < '14:30':
                log('已有信号但生成于 %s（早于窗口），将重新生成' % hhmm)
                return False
        return True
    except Exception:
        return False


def run_once():
    import daily_signal as S
    import market
    df, meta = market.get(verbose=True)
    res = S.build()
    return res, meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='14:35', help='窗口开始（探路，不推送）')
    ap.add_argument('--earliest', default='14:41', help='最早可采用的时点')
    ap.add_argument('--until', default='14:47', help='截止时间')
    ap.add_argument('--interval', type=int, default=90)
    ap.add_argument('--now', action='store_true')
    ap.add_argument('--capital', type=float, default=44100)
    a = ap.parse_args()

    today = datetime.now().strftime('%Y%m%d')
    if already_done(today):
        log('今天已有正式信号，跳过')
        return

    def at(hhmm):
        h, m = map(int, hhmm.split(':'))
        return datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)

    earliest, deadline = at(a.earliest), at(a.until)

    attempts = 0
    ok_probe = False
    while True:
        attempts += 1
        now = datetime.now()
        log('第 %d 次尝试（%s）' % (attempts, '正式' if now >= earliest else '探路'))
        try:
            import daily_signal as S
            res = S.build()
            ok_probe = True
            if now < earliest:
                log('数据源正常，等 %s 正式生成' % a.earliest)
            else:
                txt = S.render(res, a.capital)
                import json
                with open(os.path.join(OUT, 'signal_%s.json' % today), 'w', encoding='utf-8') as f:
                    json.dump(res, f, ensure_ascii=False, indent=1)
                with open(os.path.join(OUT, 'signals_log.txt'), 'a', encoding='utf-8') as f:
                    f.write('\n' + '=' * 60 + '\n' + txt + '\n')
                print(txt)
                if res['signal'] == 'OPEN':
                    import notify
                    for r in notify.push(txt):
                        log('[push] ' + str(r))
                else:
                    log('空仓日，不推送')
                log('信号已生成（第 %d 次尝试，%s）' % (attempts, now.strftime('%H:%M')))
                return
        except Exception as e:
            log('失败: %s' % str(e)[:120])

        now = datetime.now()
        if now >= deadline:
            log('已达截止时间 %s，推送告警' % a.until)
            try:
                import notify
                notify.push('【A股信号系统告警 %s】\n\n'
                            '行情数据获取失败，已尝试 %d 次。\n'
                            '今日可能无法生成买入信号。\n'
                            '请手动检查网络或稍后运行 python daily_signal.py' % (
                                now.strftime('%m-%d %H:%M'), attempts))
            except Exception:
                pass
            return
        wait = min(a.interval, max(10, (deadline - now).total_seconds()))
        log('等待 %d 秒后重试' % wait)
        time.sleep(wait)


if __name__ == '__main__':
    main()
