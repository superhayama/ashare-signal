# -*- coding: utf-8 -*-
"""推送排版模板：手机上清晰可读的纯文本格式"""
CIRC = '①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮'


def num(i):
    return CIRC[i] if i < len(CIRC) else '%d.' % (i + 1)


def allocate(picks, amount):
    """把钱等权分配成整百股，买不起一手的剔除；余钱轮流补手"""
    cand = [dict(code=p['code'], name=p['name'], price=p['price'],
                 lbc=p.get('lbc'), fund_ratio=p.get('fund_ratio'),
                 zbc=p.get('zbc')) for p in picks]
    while True:
        if not cand:
            return []
        per = amount / len(cand)
        keep = [c for c in cand if c['price'] * 100 <= per]
        if len(keep) == len(cand):
            break
        cand = keep
    out = []
    for c in cand:
        sh = int((amount / len(cand)) / c['price'] / 100) * 100
        if sh >= 100:
            out.append(dict(code=c['code'], name=c['name'], price=c['price'],
                            lbc=c.get('lbc'), fund_ratio=c.get('fund_ratio'),
                            zbc=c.get('zbc'), shares=sh, cost=round(sh * c['price'], 2)))
    left = amount - sum(x['cost'] for x in out)
    while True:
        added = False
        for x in sorted(out, key=lambda z: z['price']):
            if left >= x['price'] * 100:
                x['shares'] += 100
                x['cost'] = round(x['shares'] * x['price'], 2)
                left -= x['price'] * 100
                added = True
        if not added:
            break
    return out


def render_signal(res, total_capital=None):
    """每日信号"""
    L = ['【A股信号 %s】' % res['time'][5:16], '']
    L.append('■ 市场')
    L.append('涨停 %d 家' % res['n_lu'])
    L.append('60日均值 %.0f' % res['m60'])
    L.append('z = %+.2f' % res['z'])
    L.append('')

    if res['signal'] == 'FLAT':
        L.append('■ 结论')
        L.append('空仓')
        L.append('')
        L.append('明日无持仓，不用操作')
        L.append('空仓日收益 0，不亏')
        return '\n'.join(L)

    tier_txt = {1.0: '满仓', 0.6: '六成仓', 0.3: '三成仓'}.get(res['weight'], '轻仓')

    # 资金分配（跟纸上账本同一套算法）
    if total_capital:
        alloc = allocate(res['picks'], total_capital * res['weight'])
    else:
        alloc = [dict(code=p['code'], name=p['name'], price=p['price'], lbc=p.get('lbc'),
                      fund_ratio=p.get('fund_ratio'), zbc=p.get('zbc'),
                      shares=None, cost=None) for p in res['picks']]

    L.append('■ 结论')
    L.append('开仓 %d 只　%s' % (len(alloc), tier_txt))
    L.append('')
    if not alloc:
        L.append('■ 注意')
        L.append('资金不足，买不起任何一只')
        L.append('每只预算 %.0f 元' % (total_capital * res['weight'] / max(res['k'], 1)))
        return '\n'.join(L)

    L.append('■ 买入清单')
    for i, x in enumerate(alloc):
        L.append('%s %s %s' % (num(i), x['name'], x['code']))
        line = '　%.2f 元' % x['price']
        if x['shares']:
            line += ' × %d 股 = %d 元' % (x['shares'], x['cost'])
        L.append(line)
        # 可成交性提示
        tag = []
        if x.get('lbc') and int(x['lbc']) > 1:
            tag.append('%d连板' % int(x['lbc']))
        fr = x.get('fund_ratio')
        if fr is not None:
            if fr < 1.5:
                tag.append('封单%.1f%%(好买)' % fr)
            elif fr < 3:
                tag.append('封单%.1f%%(能买)' % fr)
            else:
                tag.append('封单%.1f%%(难买)' % fr)
        if x.get('zbc') is not None and int(x['zbc']) >= 3:
            tag.append('炸板%d次' % int(x['zbc']))
        if tag:
            L.append('　' + '　'.join(tag))
    L.append('')
    tot = sum(x['cost'] for x in alloc if x['cost'])
    if tot:
        L.append('合计 %d 元（目标仓位 %.0f%%）' % (tot, res['weight'] * 100))
    L.append('')
    L.append('■ 操作')
    L.append('14:45 就挂，不要等到 14:55')
    L.append('挂涨停价，按时间排队')
    L.append('不成交就放弃，不追高、不改半路板')
    L.append('')
    L.append('■ 明日')
    L.append('9:25 集合竞价全部卖出')
    return '\n'.join(L)


def render_buy(day, z, weight, opt, real, total_nav):
    """纸上交易买入"""
    L = ['【纸上买入 %s】' % day[5:], '']
    L.append('z = %+.2f　仓位 %.0f%%' % (z, weight * 100))
    L.append('')
    L.append('■ 清单（%d 只）' % len(opt))
    for i, x in enumerate(opt):
        L.append('%s %s %s' % (num(i), x['name'], x['code']))
        L.append('　%.2f × %d 股 = %d 元' % (x['price'], x['shares'], x['cost']))
    L.append('')
    L.append('■ 账本')
    L.append('乐观 %d 只　投入 %d 元' % (len(opt), sum(x['cost'] for x in opt)))
    L.append('现实 %d 只　投入 %d 元' % (len(real), sum(x['cost'] for x in real)))
    L.append('（现实=只成交60%且买到较弱的）')
    L.append('')
    L.append('净值 %d 元' % total_nav)
    return '\n'.join(L)


def render_settle(day, lines_opt, lines_real):
    """纸上结算"""
    L = ['【纸上结算 %s】' % day[5:], '']
    L.append('■ 乐观账本')
    L.extend(lines_opt)
    L.append('')
    L.append('■ 现实账本')
    L.extend(lines_real)
    return '\n'.join(L)


def render_sell(picks):
    """卖出提醒"""
    L = ['【今早 9:25 必须卖出】', '']
    L.append('共 %d 只' % len(picks))
    L.append('')
    for i, p in enumerate(picks):
        L.append('%s %s %s' % (num(i), p['name'], p['code']))
        L.append('　昨收 %.2f' % p['price'])
    L.append('')
    L.append('■ 操作')
    L.append('集合竞价挂跌停价卖出')
    L.append('（会按开盘价成交，不是跌停价）')
    L.append('')
    L.append('不成交的 9:30 后市价清')
    L.append('不看盘、不等反弹、不留到收盘')
    return '\n'.join(L)
