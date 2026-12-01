# -*- coding: utf-8 -*-
"""推送通道：企业微信 / Server酱 / Telegram / 邮件 / 桌面通知 / 文件
配置写在 config.json，只启用填了参数的那几个。
"""
import json
import os
import smtplib
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
from email.mime.text import MIMEText
from email.header import Header

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, 'config.json')


def load_cfg():
    cfg = {}
    # 环境变量优先（云端用）
    if os.environ.get('PUSHPLUS_TOKEN'):
        cfg['pushplus_token'] = os.environ['PUSHPLUS_TOKEN']
    if os.environ.get('WECOM_WEBHOOK'):
        cfg['wecom_webhook'] = os.environ['WECOM_WEBHOOK']
    if os.environ.get('SERVERCHAN_KEY'):
        cfg['serverchan_key'] = os.environ['SERVERCHAN_KEY']
    if os.environ.get('TG_TOKEN'):
        cfg['telegram_token'] = os.environ['TG_TOKEN']
    if os.environ.get('TG_CHAT'):
        cfg['telegram_chat'] = os.environ['TG_CHAT']
    # 再读本地 config.json（本地用）
    if os.path.exists(CFG_PATH):
        try:
            with open(CFG_PATH, encoding='utf-8') as f:
                disk = json.load(f)
            for k, v in disk.items():
                cfg.setdefault(k, v)
        except Exception:
            pass
    return cfg


def _post(url, payload, headers=None):
    data = json.dumps(payload).encode('utf-8')
    h = {'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method='POST')
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode('utf-8', 'ignore')


def pushplus(text, cfg):
    """PushPlus 推送到微信（txt 模板，保留换行，手机上最清晰）"""
    tok = cfg.get('pushplus_token')
    if not tok:
        return None
    url = 'https://www.pushplus.plus/send'
    payload = {'token': tok, 'title': text.split('\n')[0][:100],
               'content': text, 'template': 'txt'}
    r = _post(url, payload)
    try:
        j = json.loads(r)
        return 'pushplus: %s %s' % (j.get('code'), j.get('msg'))
    except Exception:
        return 'pushplus: ' + r[:80]


def wecom(text, cfg):
    url = cfg.get('wecom_webhook')
    if not url:
        return None
    r = _post(url, {'msgtype': 'text', 'text': {'content': text}})
    return 'wecom: ' + r[:80]


def serverchan(text, cfg):
    key = cfg.get('serverchan_key')
    if not key:
        return None
    title = text.split('\n')[0][:60]
    if key.startswith('sctp'):
        url = 'https://%s.push.ft07.com/send' % key.split('t')[0]
        payload = {'title': title, 'desp': text.replace('\n', '\n\n')}
    else:
        url = 'https://sctapi.ftqq.com/%s.send' % key
        payload = {'title': title, 'desp': text.replace('\n', '\n\n')}
    req = urllib.request.Request(url, data=urllib.parse.urlencode(payload).encode(),
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req, timeout=15) as r:
        return 'serverchan: ' + r.read().decode('utf-8', 'ignore')[:80]


def telegram(text, cfg):
    tok = cfg.get('telegram_token')
    chat = cfg.get('telegram_chat')
    if not (tok and chat):
        return None
    url = 'https://api.telegram.org/bot%s/sendMessage' % tok
    r = _post(url, {'chat_id': chat, 'text': text, 'disable_web_page_preview': True})
    return 'telegram: ' + r[:60]


def email(text, cfg):
    c = cfg.get('email') or {}
    if not c.get('smtp_host'):
        return None
    msg = MIMEText(text, 'plain', 'utf-8')
    msg['Subject'] = Header(text.split('\n')[0][:60], 'utf-8')
    msg['From'] = c['user']
    msg['To'] = c.get('to', c['user'])
    if c.get('ssl', True):
        srv = smtplib.SMTP_SSL(c['smtp_host'], c.get('port', 465),
                               context=ssl.create_default_context())
    else:
        srv = smtplib.SMTP(c['smtp_host'], c.get('port', 25))
        srv.starttls()
    srv.login(c['user'], c['pass'])
    srv.sendmail(c['user'], [c.get('to', c['user'])], msg.as_string())
    srv.quit()
    return 'email: sent'


def toast(text, cfg):
    """Windows 桌面通知（右下角气泡）"""
    if not cfg.get('toast', True):
        return None
    title = 'A股信号'
    body = text.split('\n')[0][:120]
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]|Out-Null;"
        "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$x=$t.GetElementsByTagName('text');"
        "$x.Item(0).AppendChild($t.CreateTextNode('%s'))|Out-Null;"
        "$x.Item(1).AppendChild($t.CreateTextNode('%s'))|Out-Null;"
        "$n=[Windows.UI.Notifications.ToastNotification]::new($t);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('A股信号').Show($n);"
    ) % (title, body.replace("'", "''"))
    try:
        subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                       capture_output=True, timeout=15)
        return 'toast: shown'
    except Exception as e:
        return 'toast: fail %s' % e


def push(text, cfg=None, prefix=''):
    cfg = cfg or load_cfg()
    results = []
    for fn in (pushplus, wecom, serverchan, telegram, email, toast):
        try:
            r = fn(text, cfg)
            if r:
                results.append(r)
        except Exception as e:
            results.append('%s 失败: %s' % (fn.__name__, e))
    if not results:
        return ['未配置任何推送通道（在 config.json 里填 wecom_webhook 或 serverchan_key）']
    return results


if __name__ == '__main__':
    msg = sys.argv[1] if len(sys.argv) > 1 else '测试推送\n这是一条 A股信号 测试消息'
    for r in push(msg):
        print(r)
