# -*- coding: utf-8 -*-
"""云端入口：在 GitHub Actions 上运行，等到指定的北京时间再生成信号并推送

GitHub Actions 的 runner 是 UTC 时区，cron 也有几分钟到十几分钟延迟。
所以策略是：提前启动 → 内部 sleep 等到目标时点 → 执行。
"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

CN = timezone(timedelta(hours=8))


def cn_now():
    return datetime.now(CN)


def log(msg):
    print('[%s] %s' % (cn_now().strftime('%H:%M:%S'), msg), flush=True)


def wait_until(hh, mm):
    """等到北京时间 hh:mm"""
    while True:
        now = cn_now()
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        delta = (target - now).total_seconds()
        if delta <= 0:
            return
        if delta > 60:
            log('等待到 %02d:%02d，还需 %.0f 分钟' % (hh, mm, delta / 60))
            time.sleep(min(delta - 55, 300))
        else:
            time.sleep(min(delta, 20))


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='14:35')
    ap.add_argument('--earliest', default='14:41')
    ap.add_argument('--until', default='14:47')
    ap.add_argument('--now', action='store_true', help='立即执行，不等待')
    ap.add_argument('--capital', type=float, default=44100)
    a = ap.parse_args()

    sh, sm = map(int, a.start.split(':'))
    eh, em = map(int, a.earliest.split(':'))
    uh, um = map(int, a.until.split(':'))

    log('云端信号服务启动（北京时间 %s）' % cn_now().strftime('%Y-%m-%d %H:%M'))
    log('窗口: %s 探路 / %s 正式 / %s 截止' % (a.start, a.earliest, a.until))

    if not a.now:
        wait_until(sh, sm)
        log('进入窗口')

    import daily_signal as S

    attempts = 0
    deadline = cn_now().replace(hour=uh, minute=um, second=0, microsecond=0)

    while True:
        attempts += 1
        now = cn_now()
        eligible = a.now or now >= now.replace(hour=eh, minute=em, second=0, microsecond=0)
        log('第 %d 次尝试（%s）' % (attempts, '正式' if eligible else '探路'))
        try:
            res = S.build()
            if not eligible:
                log('数据源正常，等 %s 正式生成' % a.earliest)
            else:
                txt = S.render(res, a.capital)
                print(txt, flush=True)
                # 输出到 GitHub Actions summary
                step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
                if step_summary:
                    try:
                        with open(step_summary, 'a', encoding='utf-8') as f:
                            f.write('```\n%s\n```\n' % txt)
                    except Exception:
                        pass
                # 保存信号供后续 job 使用
                import json
                os.makedirs('out', exist_ok=True)
                with open('out/signal_today.json', 'w', encoding='utf-8') as f:
                    json.dump(res, f, ensure_ascii=False, indent=1)
                if res['signal'] == 'OPEN':
                    import notify
                    for r in notify.push(txt, prefix='[cloud]'):
                        log(str(r))
                else:
                    log('空仓日，不推送')
                log('完成（第 %d 次尝试）' % attempts)
                return 0
        except Exception as e:
            log('失败: %s' % str(e)[:150])

        now = cn_now()
        if now >= deadline:
            log('已达截止时间，推送告警')
            try:
                import notify
                notify.push('【A股信号系统告警 %s】\n\n'
                            '云端执行失败，已尝试 %d 次。\n'
                            '今日未生成买入信号。\n'
                            '请手动核查：GitHub Actions 日志' % (
                                now.strftime('%m-%d %H:%M'), attempts), prefix='[cloud]')
            except Exception:
                pass
            return 1
        wait_s = min(90, max(10, (deadline - now).total_seconds()))
        log('等待 %d 秒后重试' % wait_s)
        time.sleep(wait_s)


if __name__ == '__main__':
    sys.exit(main())
