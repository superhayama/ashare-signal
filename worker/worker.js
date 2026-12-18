// A股涨停隔夜策略 —— 纯 Cloudflare Worker
//
// 严格复现 Python 回测版逻辑（17 年验证）
//   原版年化 +396.7%，去掉 r5 后 +399.6%，回撤 -7.3%，17/17 年正收益
//
// 选股因子（与回测一致）：
//   -市值 + 0.8×连板数 + 0.4×开盘涨幅 + 0.3×日内拉升
//
// 过滤（与回测一致 + 实盘必要保守化）：
//   主板 / 盘中打开过(low<收盘×0.9985) / 换手≥4% / 成交额≥1亿 / 市值1-800亿 / 非ST
//   封单比≤3%（回测未考虑可成交性，这是保证买得到的必要约束）
//
// 数据源（都带重试）：
//   涨停池  东财 push2ex        1 请求
//   行情    腾讯 qt.gtimg.cn    1~4 批（每批 60 只）
//
// cron（UTC）：
//   "41,45 6 * * 1-5"  北京 14:41 主 + 14:45 兜底
//   "10 7 * * 1-5"     北京 15:10 归档涨停家数
//   "20 1 * * 1-5"     北京 09:20 结算昨日 + 卖出提醒

const ZTP = 'https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=0&pagesize=800&sort=fbt%3Aasc&date=';
const TX = 'https://qt.gtimg.cn/q=';
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';

const CFG = {
  K_MAX: 10,
  tiers: [[1.0, 1.0], [0.0, 0.6], [-1.0, 0.3]],
  min_turn: 4.0,
  min_amt_yi: 1.0,
  min_mv_yi: 1.0,
  max_mv_yi: 800,
  max_fund_ratio: 3.0,
  capital: 44100,
  watch: false,
};

const CIRC = '①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮';

// ---------- 时间 ----------
function cnNow() { return new Date(Date.now() + 8 * 3600 * 1000); }
function cnDateStr(d = cnNow()) { return d.toISOString().slice(0, 10); }
function cnDateCompact(d = cnNow()) { return cnDateStr(d).replace(/-/g, ''); }
function fmtTime(d = cnNow()) { return d.toISOString().slice(11, 16); }
function isWeekend() { const d = cnNow().getUTCDay(); return d === 0 || d === 6; }
function prevWorkday(dateStr, n = 1) {
  let d = new Date(dateStr + 'T00:00:00Z');
  let c = 0;
  while (c < n) {
    d = new Date(d.getTime() - 86400000);
    const wd = d.getUTCDay();
    if (wd !== 0 && wd !== 6) c++;
  }
  return d.toISOString().slice(0, 10);
}

async function push(env, title, text) {
  if (!env.PUSHPLUS) return 'no-token';
  try {
    const r = await fetch('https://www.pushplus.plus/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: env.PUSHPLUS, title, content: text, template: 'txt' }),
    });
    return String(r.status);
  } catch (e) { return 'fail:' + e.message; }
}

// 带超时与重试的 GET
async function fetchRetry(url, opts = {}, tries = 4, label = '') {
  let lastErr = '';
  for (let i = 0; i < tries; i++) {
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 9000);
      const r = await fetch(url, Object.assign({ signal: ctrl.signal }, opts));
      clearTimeout(timer);
      if (r.ok) return await r.text();
      lastErr = 'HTTP ' + r.status;
    } catch (e) {
      lastErr = e.message;
    }
    if (i < tries - 1) await new Promise(res => setTimeout(res, 350 * (i + 1)));
  }
  throw new Error((label || 'fetch') + ' 失败: ' + lastErr);
}

// ---------- 数据 ----------
async function fetchPool(dateStr) {
  const d = dateStr || cnDateCompact();
  const txt = await fetchRetry(ZTP + d, {
    headers: { 'User-Agent': UA, 'Referer': 'https://quote.eastmoney.com/' },
  }, 5, '涨停池');
  const j = JSON.parse(txt);
  const data = j.data;
  if (!data || !data.pool) throw new Error('涨停池无数据 rc=' + j.rc);
  const seen = new Set();
  const pool = [];
  for (const it of data.pool) {
    if (seen.has(it.c)) continue;
    seen.add(it.c);
    pool.push({
      code: it.c, name: it.n, price: it.p / 1000,
      amount_yi: (it.amount || 0) / 1e8,
      turn: it.hs || 0,
      lbc: it.lbc || 1,
      fund_ratio: (it.fund || 0) / Math.max(it.ltsz || 1, 1) * 100,
      zbc: it.zbc || 0,
    });
  }
  return { tc: data.tc, pool };
}

// 腾讯批量行情：字段 3现价 4昨收 5开盘 33最高 34最低 38换手 44流通市值(亿)
async function fetchQuotes(codes, debug = false) {
  const out = {};
  const errs = [];
  for (let i = 0; i < codes.length; i += 60) {
    const b = codes.slice(i, i + 60);
    const q = b.map(c => (c.startsWith('6') ? 'sh' : 'sz') + c).join(',');
    try {
      const txt = await fetchRetry(TX + q, {
        headers: { 'User-Agent': UA, 'Referer': 'https://gu.qq.com/' },
      }, 4, '腾讯行情');
      const re = /v_(\w+)="([^"]*)"/g;
      let m;
      while ((m = re.exec(txt)) !== null) {
        const code = m[1].slice(2);
        const f = m[2].split('~');
        if (f.length < 46) continue;
        const open = parseFloat(f[5]), prev = parseFloat(f[4]);
        if (!(open > 0) || !(prev > 0)) continue;
        out[code] = {
          price: parseFloat(f[3]), prev, open,
          high: parseFloat(f[33]), low: parseFloat(f[34]),
          turn: parseFloat(f[38]),
          mv: parseFloat(f[44]) * 1e8,
        };
      }
    } catch (e) { errs.push(e.message.slice(0, 70)); }
  }
  if (debug) out.__err = errs;
  return out;
}

async function history(env, n = 60) {
  const today = cnDateStr();
  const out = [];
  let d = new Date(today + 'T00:00:00Z');
  for (let i = 0; i < n * 2 && out.length < n; i++) {
    d = new Date(d.getTime() - 86400000);
    const wd = d.getUTCDay();
    if (wd === 0 || wd === 6) continue;
    const ds = d.toISOString().slice(0, 10);
    const v = await env.ASHARE.get('lu:' + ds);
    if (v !== null) out.push(parseInt(v));
  }
  return out;
}

// ---------- 策略 ----------
function tierOf(z) {
  for (const [lo, w] of CFG.tiers) if (z > lo) return w;
  return 0.0;
}
function zs(arr) {
  const m = arr.reduce((a, b) => a + b, 0) / arr.length;
  const v = arr.reduce((a, b) => a + (b - m) ** 2, 0) / arr.length;
  const sd = Math.sqrt(v) || 1;
  return arr.map(x => (x - m) / sd);
}

function select(pool, quotes, k) {
  const all_n = pool.length;
  const c = [];
  for (const x of pool) {
    if (!/^(00|60)/.test(x.code)) continue;
    if (x.turn < CFG.min_turn) continue;
    if (x.amount_yi < CFG.min_amt_yi) continue;
    if (/ST|退/.test(x.name)) continue;
    if (x.fund_ratio > CFG.max_fund_ratio) continue;
    const q = quotes[x.code];
    if (!q) continue;
    if (q.low >= x.price * 0.9985) continue;              // 全天封死买不到
    const mv = q.mv / 1e8;
    if (mv < CFG.min_mv_yi || mv > CFG.max_mv_yi) continue;
    c.push(Object.assign({}, x, {
      mv_yi: mv,
      open_pct: q.open / q.prev - 1,
      intraday: x.price / q.open - 1,
    }));
  }
  const cand_n = c.length;
  if (c.length === 0) return { picks: [], cand_n, all_n };
  const zmv = zs(c.map(x => x.mv_yi));
  const zlbc = zs(c.map(x => x.lbc));
  const zop = zs(c.map(x => x.open_pct));
  const zin = zs(c.map(x => x.intraday));
  c.forEach((x, i) => {
    x.score = -zmv[i] + 0.8 * zlbc[i] + 0.4 * zop[i] + 0.3 * zin[i];
  });
  c.sort((a, b) => b.score - a.score);
  return { picks: c.slice(0, Math.max(k, 0)), cand_n, all_n };
}

function allocate(picks, amount) {
  let cand = picks.map(p => ({ code: p.code, name: p.name, price: p.price,
                               lbc: p.lbc, fund_ratio: p.fund_ratio }));
  while (true) {
    if (cand.length === 0) return [];
    const per = amount / cand.length;
    const keep = cand.filter(c => c.price * 100 <= per);
    if (keep.length === cand.length) break;
    cand = keep;
  }
  const out = [];
  for (const c of cand) {
    const sh = Math.floor((amount / cand.length) / c.price / 100) * 100;
    if (sh >= 100) out.push(Object.assign({}, c, { shares: sh, cost: sh * c.price }));
  }
  let left = amount - out.reduce((a, b) => a + b.cost, 0);
  while (true) {
    let added = false;
    for (const x of out.slice().sort((a, b) => a.price - b.price)) {
      if (left >= x.price * 100) {
        x.shares += 100;
        x.cost = x.shares * x.price;
        left -= x.price * 100;
        added = true;
      }
    }
    if (!added) break;
  }
  return out;
}

function renderSignal(ctx) {
  const { n_lu, mean60, z, weight, alloc, now, cand_n, watch } = ctx;
  const tag = watch ? '【观察·不交易】' : '';
  const L = [tag + '【A股信号 ' + now + '】', ''];
  L.push('■ 市场');
  L.push('涨停 ' + n_lu + ' 家');
  L.push('60日均值 ' + mean60.toFixed(0));
  L.push('z = ' + (z >= 0 ? '+' : '') + z.toFixed(2));
  L.push('');
  if (weight === 0 || alloc.length === 0) {
    L.push('■ 结论');
    L.push('空仓');
    L.push('');
    L.push('明日无持仓，不用操作');
    L.push('空仓日收益 0，不亏');
    return L.join('\n');
  }
  const tierTxt = weight >= 1 ? '满仓' : weight >= 0.6 ? '六成仓' : '三成仓';
  L.push('■ 结论');
  L.push(tierTxt + '　' + alloc.length + ' 只（候选 ' + cand_n + ' 只）');
  L.push('');
  L.push('■ 买入清单');
  alloc.forEach((x, i) => {
    L.push((CIRC[i] || (i + 1) + '.') + ' ' + x.name + ' ' + x.code);
    let line = '　' + x.price.toFixed(2) + ' 元 × ' + x.shares + ' 股 = ' + Math.round(x.cost) + ' 元';
    if (x.lbc > 1) line += '　' + x.lbc + '连板';
    L.push(line);
    const fr = x.fund_ratio || 0;
    L.push('　封单' + fr.toFixed(1) + '%' + (fr < 1.5 ? '(好买)' : fr < 2.5 ? '(能买)' : '(偏厚)'));
  });
  L.push('');
  L.push('合计 ' + Math.round(alloc.reduce((a, b) => a + b.cost, 0)) + ' 元（目标仓位 ' + (weight * 100).toFixed(0) + '%）');
  L.push('');
  if (watch) {
    L.push('■ 观察模式');
    L.push('只记录，不建议下单');
  } else {
    L.push('■ 操作');
    L.push('14:45 就挂，不要等到 14:55');
    L.push('挂涨停价，按时间排队');
    L.push('不成交就放弃，不追高、不改半路板');
    L.push('');
    L.push('■ 明日');
    L.push('9:25 集合竞价全部卖出');
  }
  return L.join('\n');
}

// ---------- 主流程 ----------
async function runSignal(env, force = false) {
  const watch = CFG.watch;
  const today = cnDateStr();
  if (!force) {
    const done = await env.ASHARE.get('lastrun:' + today);
    if (done) return '[' + fmtTime() + '] 今天已生成（' + done + '），跳过';
  }

  const { tc, pool } = await fetchPool();
  const hist = await history(env, 60);
  if (hist.length < 20) throw new Error('历史不足 ' + hist.length + ' 天');

  const mean60 = hist.reduce((a, b) => a + b, 0) / hist.length;
  const sd = Math.sqrt(hist.reduce((a, b) => a + (b - mean60) ** 2, 0) / hist.length) || 1;
  const z = (tc - mean60) / sd;
  const weight = tierOf(z);
  const k = weight > 0 ? Math.max(1, Math.round(CFG.K_MAX * weight)) : 0;

  const pre = pool.filter(x => /^(00|60)/.test(x.code) && x.turn >= CFG.min_turn
    && x.amount_yi >= CFG.min_amt_yi && !/ST|退/.test(x.name)
    && x.fund_ratio <= CFG.max_fund_ratio);
  const quotes = k > 0 ? await fetchQuotes(pre.map(x => x.code)) : {};
  const sel = k > 0 ? select(pool, quotes, k) : { picks: [], cand_n: 0, all_n: pool.length };
  const alloc = allocate(sel.picks, CFG.capital * weight);

  const now = cnDateStr() + ' ' + fmtTime();
  const txt = renderSignal({ n_lu: tc, mean60, z, weight, alloc, now, cand_n: sel.cand_n, watch });

  const rec = {
    date: today, time: fmtTime(), tc, mean60: +mean60.toFixed(2), z: +z.toFixed(3),
    weight, cand_n: sel.cand_n, pool_n: sel.all_n, watch,
    alloc: alloc.map(x => ({ code: x.code, name: x.name, price: x.price, shares: x.shares })),
  };
  await env.ASHARE.put('sig:' + today, JSON.stringify(rec), { expirationTtl: 86400 * 90 });
  await env.ASHARE.put('lu:' + today, String(tc), { expirationTtl: 86400 * 200 });

  if (alloc.length > 0) {
    await push(env, (watch ? '[观察]' : '') + 'A股信号', txt);
    await env.ASHARE.put('pos:latest', JSON.stringify({ date: today, watch, alloc: rec.alloc }),
      { expirationTtl: 86400 * 7 });
    await env.ASHARE.put('lastrun:' + today, 'OPEN ' + alloc.length + '只', { expirationTtl: 86400 * 7 });
    return txt;
  }
  await env.ASHARE.put('lastrun:' + today, 'FLAT z=' + z.toFixed(2), { expirationTtl: 86400 * 7 });
  return '[空仓] z=' + z.toFixed(2) + ' 涨停' + tc + '家 候选' + sel.cand_n + '只，不推送';
}

async function runArchive(env) {
  const today = cnDateStr();
  const { tc } = await fetchPool();
  await env.ASHARE.put('lu:' + today, String(tc), { expirationTtl: 86400 * 200 });
  return '[' + fmtTime() + '] 归档 ' + today + ' 涨停 ' + tc + ' 家';
}

async function runSettle(env) {
  const today = cnDateStr();
  const prev = prevWorkday(today);
  const pre = await env.ASHARE.get('settle:' + prev);
  if (pre) {
    const old = JSON.parse(pre);
    return '[' + fmtTime() + '] 昨日(' + prev + ')已结算：' + old.n + '只 平均' + old.avg + '%';
  }
  const raw = await env.ASHARE.get('sig:' + prev);
  if (!raw) return '[' + fmtTime() + '] 昨日(' + prev + ')无信号记录';
  const s = JSON.parse(raw);
  if (!s.alloc || s.alloc.length === 0) return '[' + fmtTime() + '] 昨日空仓，无需结算';

  const codes = s.alloc.map(x => x.code);
  const q = await fetchQuotes(codes);
  const rows = [];
  let sum = 0, n = 0;
  for (const x of s.alloc) {
    const o = q[x.code];
    if (!o) continue;
    const r = o.open / x.price - 1;
    rows.push({ code: x.code, name: x.name, buy: x.price, sell: o.open,
                ret: +(r * 100).toFixed(2) });
    sum += r; n++;
  }
  if (n === 0) return '[' + fmtTime() + '] 结算失败：拉不到行情';
  const avg = sum / n - 0.0011;
  await env.ASHARE.put('settle:' + prev, JSON.stringify({
    date: prev, n, avg: +(avg * 100).toFixed(3), rows,
  }), { expirationTtl: 86400 * 365 });
  return '[' + fmtTime() + '] 昨日(' + prev + ')结算：' + n + '只 平均' + (avg * 100).toFixed(2) + '%';
}

async function runSell(env) {
  const today = cnDateStr();
  const raw = await env.ASHARE.get('pos:latest');
  if (!raw) return '[' + fmtTime() + '] 无持仓记录，不提醒';
  const pos = JSON.parse(raw);
  if (pos.date === today) return '[' + fmtTime() + '] 持仓是今天买的，明天再卖';

  const L = ['【今早 9:25 必须卖出】', ''];
  L.push(pos.date.slice(5) + ' 买入 ' + pos.alloc.length + ' 只，今天开盘全部清掉');
  L.push('');
  pos.alloc.forEach((x, i) => {
    L.push((CIRC[i] || (i + 1) + '.') + ' ' + x.name + ' ' + x.code);
    L.push('　昨收 ' + x.price.toFixed(2) + '　' + x.shares + ' 股');
  });
  L.push('');
  L.push('■ 操作');
  L.push('集合竞价挂跌停价卖出');
  L.push('（会按开盘价成交，不是跌停价）');
  L.push('');
  L.push('不成交的 9:30 后市价清');
  L.push('不看盘、不等反弹、不留到收盘');
  const txt = L.join('\n');
  const pr = await push(env, 'A股卖出提醒', txt);
  if (String(pr).startsWith('200')) {
    // 推送成功后清掉持仓记录，避免下个交易日重复提醒
    await env.ASHARE.delete('pos:latest');
    await env.ASHARE.put('sell_remind:' + today, JSON.stringify({ date: pos.date, sent: fmtTime() }), { expirationTtl: 86400 * 30 });
  } else {
    await env.ASHARE.put('sell_fail:' + today, String(pr), { expirationTtl: 86400 * 7 });
  }
  return txt + ' | push:' + pr;
}

// ---------- 时间感知的统一入口 ----------
// 任何时刻调用都可以：自己判断该干什么，幂等，重复调用无副作用。
// 这样外部定时器（UptimeRobot / cron-job.org / 本地任务）每 5 分钟叫一次就行，
// 不再依赖 Cloudflare cron 准时触发。
async function tick(env, force = false) {
  if (isWeekend()) return '周末跳过';
  const m = new Date().getUTCHours() * 60 + new Date().getUTCMinutes();
  const out = [];

  // 信号窗口：北京 14:35-14:52（UTC 395-412）
  if (m >= 395 && m <= 412) {
    const r = await runSignal(env, force);
    out.push('signal: ' + r.split('\n')[0].slice(0, 60));
  }
  // 归档窗口：北京 15:05-15:25（UTC 425-445）
  else if (m >= 425 && m <= 445) {
    const today = cnDateStr();
    const done = await env.ASHARE.get('lu:' + today);
    if (!done) out.push('archive: ' + await runArchive(env));
    else out.push('archive: 已有(' + done + ')');
  }
  // 早盘窗口：北京 09:15-09:32（UTC 75-92）
  else if (m >= 75 && m <= 92) {
    const a = await runSettle(env);
    const b = await runSell(env);
    out.push('settle: ' + a.split('\n')[0].slice(0, 50));
    out.push('sell: ' + b.split('\n')[0].slice(0, 50));
  }
  // 收盘后自检：北京 15:30（UTC 450-460）—— 今天没信号就告警
  else if (m >= 450 && m <= 470) {
    const today = cnDateStr();
    const lr = await env.ASHARE.get('lastrun:' + today);
    if (!lr) {
      const sentKey = 'alert_sent:' + today;
      const already = await env.ASHARE.get(sentKey);
      if (!already) {
        const msg = '【A股系统告警】\n\n今天（' + today + '）到 15:30 仍无信号记录。\n'
          + '可能原因：cron 未触发 / Worker 异常 / 数据源故障\n'
          + '检查：https://ashare-signal.ethalert3957.workers.dev/diag';
        const pr = await push(env, 'A股系统告警', msg);
        if (String(pr).startsWith('200')) {
          await env.ASHARE.put(sentKey, '1', { expirationTtl: 86400 * 7 });
        }
        out.push('ALERT: 今日无信号，已告警');
      } else {
        out.push('ALERT: 今日已告警过，跳过');
      }
    } else {
      out.push('ok: 今日 ' + lr);
    }
  } else {
    out.push('UTC ' + m + ' 分，不在任何处理窗口');
  }
  return out.join('\n');
}

// ---------- 入口 ----------
export default {
  async scheduled(event, env, ctx) {
    let out = '';
    try {
      // 每分钟触发一次，tick 自己判断窗口并幂等执行
      out = await tick(env);
      const stamp = new Date().toISOString();
      const prev = await env.ASHARE.get('cron_last');
      const min = new Date().getUTCMinutes();
      const actionable = /signal:|archive:|settle:|sell:|ALERT:/.test(out);
      // 首次必写（便于验证 cron 是否真的在跑），之后每 15 分钟写一次，避免占满 KV 写额度
      if (!prev || min % 15 === 0 || actionable) {
        await env.ASHARE.put('cron_last', stamp + ' | ' + out.split('\n')[0].slice(0, 100),
          { expirationTtl: 86400 * 30 });
      }
    } catch (e) {
      out = '[' + fmtTime() + '] 错误: ' + e.message;
      try { await push(env, 'A股系统告警', e.message + '\n\n' + (e.stack || '').slice(0, 800)); } catch (_) {}
    }
    console.log(out);
  },

  async fetch(request, env) {
    const u = new URL(request.url);
    const p = u.pathname;
    let out = '';
    try {
      if (p === '/tick') {
        // 外部定时器每 5 分钟调一次，自己判断该干什么
        out = await tick(env, u.searchParams.get('force') === '1');
        try {
          await env.ASHARE.put('tick_last', new Date().toISOString() + ' | ' + out.split('\n')[0].slice(0, 150),
            { expirationTtl: 86400 * 7 });
        } catch (_) {}
      }
      else if (p === '/signal') out = await runSignal(env, u.searchParams.get('force') === '1');
      else if (p === '/now') {
        const { tc, pool } = await fetchPool();
        const hist = await history(env, 60);
        const mean60 = hist.length ? hist.reduce((a, b) => a + b, 0) / hist.length : 0;
        const sd = hist.length ? Math.sqrt(hist.reduce((a, b) => a + (b - mean60) ** 2, 0) / hist.length) : 1;
        const z = hist.length ? (tc - mean60) / sd : 0;
        const weight = tierOf(z);
        const k = weight > 0 ? Math.max(1, Math.round(CFG.K_MAX * weight)) : 0;
        const pre = pool.filter(x => /^(00|60)/.test(x.code) && x.turn >= CFG.min_turn
          && x.amount_yi >= CFG.min_amt_yi && !/ST|退/.test(x.name)
          && x.fund_ratio <= CFG.max_fund_ratio);
        const quotes = await fetchQuotes(pre.map(x => x.code), true);
        const qn = Object.keys(quotes).filter(k => k !== '__err').length;
        const sel = select(pool, quotes, k);
        const alloc = allocate(sel.picks, CFG.capital * weight);
        out = renderSignal({ n_lu: tc, mean60, z, weight, alloc,
                             now: cnDateStr() + ' ' + fmtTime(),
                             cand_n: sel.cand_n, watch: CFG.watch })
          + '\n\n--- 调试 ---\n涨停池 ' + sel.all_n + ' / 初筛 ' + pre.length
          + ' / 行情 ' + qn + ' / 终选 ' + sel.cand_n + ' / 选中 ' + sel.picks.length
          + ' / 历史 ' + hist.length + '天'
          + (quotes.__err && quotes.__err.length ? '\n错误: ' + quotes.__err.join(' | ') : '');
      }
      else if (p === '/settle') out = await runSettle(env);
      else if (p === '/archive') out = await runArchive(env);
      else if (p === '/sell') out = await runSell(env);
      else if (p === '/diag') out = await diagnose(env);
      else if (p === '/watch') { CFG.watch = u.searchParams.get('on') === '1'; out = 'watch=' + CFG.watch; }
      else if (p === '/status') {
        const lu = await env.ASHARE.get('lu:' + cnDateStr());
        const lr = await env.ASHARE.get('lastrun:' + cnDateStr());
        const sig = await env.ASHARE.get('sig:' + cnDateStr());
        const st = await env.ASHARE.get('settle:' + prevWorkday(cnDateStr()));
        const pos = await env.ASHARE.get('pos:latest');
        out = JSON.stringify({ now: cnDateStr() + ' ' + fmtTime(), watch: CFG.watch,
          today_lu: lu, lastrun: lr,
          signal: sig ? JSON.parse(sig) : null,
          last_settle: st ? JSON.parse(st) : null,
          cron_last: await env.ASHARE.get('cron_last'),
          tick_last: await env.ASHARE.get('tick_last'),
          position: pos ? JSON.parse(pos) : null }, null, 1);
      }
      else out = 'A股信号 Worker\n\n/now /signal /settle /archive /sell /diag /status /watch?on=1';
    } catch (e) {
      out = 'error: ' + e.message + '\n' + (e.stack || '');
    }
    return new Response(out, { headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
  },
};

async function diagnose(env) {
  const L = [];
  const ok = b => (b ? '✔' : '✘');
  L.push('A股信号系统自检');
  L.push('北京时间 ' + cnDateStr() + ' ' + fmtTime());
  L.push('');
  L.push('【1. 时间】');
  const utcMin = new Date().getUTCHours() * 60 + new Date().getUTCMinutes();
  L.push('  ' + ok(true) + ' UTC 分钟 ' + utcMin + '（信号窗口 400-410）');
  L.push('');
  L.push('【2. KV 历史】');
  const hist = await history(env, 60);
  L.push('  ' + ok(hist.length >= 20) + ' 可用 ' + hist.length + ' 天');
  if (hist.length) {
    const m = hist.reduce((a, b) => a + b, 0) / hist.length;
    const sd = Math.sqrt(hist.reduce((a, b) => a + (b - m) ** 2, 0) / hist.length) || 1;
    L.push('  均值 ' + m.toFixed(1) + ' 标准差 ' + sd.toFixed(1));
    L.push('  最近5天(左新右旧) ' + hist.slice(0, 5).join(', '));
  }
  L.push('');
  L.push('【3. 数据源】');
  try {
    const t0 = Date.now();
    const { tc, pool } = await fetchPool();
    L.push('  ' + ok(true) + ' 涨停池 ' + (Date.now() - t0) + 'ms 涨停' + tc + '家 池' + pool.length + '条');
    const pre = pool.filter(x => /^(00|60)/.test(x.code) && x.turn >= CFG.min_turn
      && x.amount_yi >= CFG.min_amt_yi && !/ST|退/.test(x.name) && x.fund_ratio <= CFG.max_fund_ratio);
    const t1 = Date.now();
    const q = await fetchQuotes(pre.map(x => x.code), true);
    const qn = Object.keys(q).filter(k => k !== '__err').length;
    L.push('  ' + ok(qn >= pre.length * 0.9) + ' 腾讯行情 ' + (Date.now() - t1) + 'ms 初筛' + pre.length + '只 拿到' + qn + '只');
    if (q.__err && q.__err.length) L.push('    错误: ' + q.__err.join(' | ').slice(0, 200));
    const sel = select(pool, q, 99);
    L.push('  ' + ok(sel.cand_n > 0) + ' 终选候选 ' + sel.cand_n + ' 只');
  } catch (e) { L.push('  ' + ok(false) + ' ' + e.message); }
  L.push('');
  L.push('【4. 今日】');
  L.push('  模式：' + (CFG.watch ? '观察' : '真实推荐'));
  L.push('  信号：' + ((await env.ASHARE.get('lastrun:' + cnDateStr())) || '未生成'));
  L.push('');
  L.push('【5. 参数】');
  L.push('  K=' + CFG.K_MAX + ' 档位=' + JSON.stringify(CFG.tiers));
  L.push('  换手>=' + CFG.min_turn + '% 额>=' + CFG.min_amt_yi + '亿 市值' + CFG.min_mv_yi + '-' + CFG.max_mv_yi + '亿 封单<=' + CFG.max_fund_ratio + '%');
  return L.join('\n');
}
